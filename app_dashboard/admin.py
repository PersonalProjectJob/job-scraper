from datetime import date
from urllib.parse import urlsplit, urlunsplit

from django.contrib import admin
from django.contrib.admin.sites import NotRegistered
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.utils import timezone
from django.utils.html import format_html
from unfold.admin import ModelAdmin

from .models import TargetDomain, Keyword, ProxyConfig, DomainRunLog, JobLink, JobDetail

for model in (get_user_model(), Group):
    try:
        admin.site.unregister(model)
    except NotRegistered:
        pass


class DashboardModelAdmin(ModelAdmin):
    change_list_template = 'admin/app_dashboard/change_list_scroll.html'
    actions_on_top = False
    actions_on_bottom = True
    actions_selection_counter = False
    list_horizontal_scrollbar_top = True
    list_fullwidth = True

    class Media:
        css = {
            'all': ('app_dashboard/css/admin_submit_loading.css',),
        }
        js = ('app_dashboard/js/admin_submit_loading.js',)


class DateRangeFilterAdmin(DashboardModelAdmin):
    date_field = None
    date_from_param = 'date_from'
    date_to_param = 'date_to'
    search_placeholder = 'Tìm kiếm...'
    date_filter_label = 'Ngày'

    def _parse_date(self, value: str):
        if not value:
            return None
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if not self.date_field:
            return queryset

        raw_date_from = getattr(request, '_date_range_from', request.GET.get(self.date_from_param, ''))
        raw_date_to = getattr(request, '_date_range_to', request.GET.get(self.date_to_param, ''))
        date_from = self._parse_date(raw_date_from)
        date_to = self._parse_date(raw_date_to)

        if date_from:
            queryset = queryset.filter(**{f'{self.date_field}__date__gte': date_from})
        if date_to:
            queryset = queryset.filter(**{f'{self.date_field}__date__lte': date_to})

        return queryset

    def changelist_view(self, request, extra_context=None):
        raw_date_from = request.GET.get(self.date_from_param, '')
        raw_date_to = request.GET.get(self.date_to_param, '')
        request._date_range_from = raw_date_from
        request._date_range_to = raw_date_to

        # Remove custom params before Django ChangeList parses lookup params,
        # otherwise admin treats them as invalid DB lookups and shows Database error.
        cleaned_get = request.GET.copy()
        cleaned_get.pop(self.date_from_param, None)
        cleaned_get.pop(self.date_to_param, None)
        request.GET = cleaned_get

        extra_context = extra_context or {}
        extra_context.update(
            {
                'date_from': raw_date_from,
                'date_to': raw_date_to,
                'date_from_param': self.date_from_param,
                'date_to_param': self.date_to_param,
                'search_placeholder': self.search_placeholder,
                'date_filter_label': self.date_filter_label,
            }
        )
        return super().changelist_view(request, extra_context=extra_context)

@admin.register(TargetDomain)
class TargetDomainAdmin(DashboardModelAdmin):
    list_display = (
        'name',
        'is_active',
        'is_harvest_enabled',
        'is_extract_enabled',
        'is_proxy_enabled',
        'created_at',
    )
    list_editable = (
        'is_active',
        'is_harvest_enabled',
        'is_extract_enabled',
        'is_proxy_enabled',
    )
    search_fields = ('name',)

    @admin.display(description='Địa điểm tìm kiếm')
    def display_search_locations(self, obj):
        locations = obj.search_locations or []
        if isinstance(locations, list):
            return ', '.join(str(location) for location in locations)
        return str(locations)

@admin.register(Keyword)
class KeywordAdmin(DashboardModelAdmin):
    list_display = ('name', 'is_active', 'created_at')
    list_editable = ('is_active',)
    search_fields = ('name',)

@admin.register(ProxyConfig)
class ProxyConfigAdmin(DashboardModelAdmin):
    list_display = ('name', 'domain', 'display_proxy_url', 'is_active', 'priority', 'updated_at')
    list_editable = ('is_active', 'priority')
    list_filter = ('is_active', 'domain')
    search_fields = ('name', 'proxy_url', 'domain__name')
    autocomplete_fields = ('domain',)

    @admin.display(description='Proxy URL')
    def display_proxy_url(self, obj):
        parts = urlsplit(obj.proxy_url)
        if not parts.username and not parts.password:
            return obj.proxy_url

        host = parts.hostname or ''
        if ':' in host and not host.startswith('['):
            host = f'[{host}]'
        port = f':{parts.port}' if parts.port else ''
        netloc = f'***:***@{host}{port}'
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


@admin.register(DomainRunLog)
class DomainRunLogAdmin(DateRangeFilterAdmin):
    change_list_template = 'admin/app_dashboard/domainrunlog/change_list.html'
    list_display = (
        'display_domain_badge',
        'display_mode_badge',
        'display_status_badge',
        'display_daily_runs',
        'display_duration',
        'display_items_count',
        'display_started_at',
        'display_error_tracker',
    )
    list_filter = ('mode', 'status', 'domain', 'run_date')
    search_fields = ('domain', 'error_message')
    date_field = 'started_at'
    search_placeholder = 'Tìm domain hoặc chi tiết lỗi...'
    date_filter_label = 'Ngày bắt đầu'
    readonly_fields = (
        'domain',
        'mode',
        'status',
        'run_date',
        'run_number',
        'configured_runs',
        'started_at',
        'finished_at',
        'items_count',
        'error_message',
    )

    def changelist_view(self, request, extra_context=None):
        today = timezone.localdate()
        today_logs = DomainRunLog.objects.filter(run_date=today)
        total_today_runs = today_logs.count()
        success_today_runs = today_logs.filter(status='SUCCESS').count()
        failed_today_runs = today_logs.filter(status='FAILED').count()
        running_now_runs = today_logs.filter(status='STARTED').count()
        
        success_rate = round((success_today_runs / total_today_runs * 100), 1) if total_today_runs > 0 else 100.0
        from django.db.models import Sum
        total_today_items = today_logs.aggregate(s=Sum('items_count'))['s'] or 0

        extra_context = extra_context or {}
        extra_context.update({
            'total_today_runs': total_today_runs,
            'success_rate': success_rate,
            'failed_today_runs': failed_today_runs,
            'running_now_runs': running_now_runs,
            'total_today_items': total_today_items,
            'active_tab': request.GET.get('status', request.GET.get('mode', 'all')),
        })
        return super().changelist_view(request, extra_context=extra_context)

    @admin.display(description='Domain', ordering='domain')
    def display_domain_badge(self, obj):
        colors = {
            'topcv': ('#10B981', 'TopCV', 'rgba(16, 185, 129, 0.15)'),
            'vnworks': ('#0284C7', 'VietnamWorks', 'rgba(2, 132, 199, 0.15)'),
            'itviec': ('#EF4444', 'ITviec', 'rgba(239, 68, 68, 0.15)'),
            'topdev': ('#F59E0B', 'TopDev', 'rgba(245, 158, 11, 0.15)'),
            'linkedin': ('#3B82F6', 'LinkedIn', 'rgba(59, 130, 246, 0.15)'),
        }
        color, name, bg = colors.get(obj.domain.lower(), ('#94A3B8', obj.domain.upper(), 'rgba(148, 163, 184, 0.15)'))
        return format_html(
            '<div style="display:inline-flex; align-items:center; gap:6px; padding:3px 10px; border-radius:8px; background:{}; border:1px solid {}; font-weight:700; font-size:12px; color:#FFFFFF;">'
            '<span style="width:7px; height:7px; border-radius:50%; background-color:{};"></span>'
            '<span>{}</span>'
            '</div>',
            bg, color, color, name
        )

    @admin.display(description='Loại Worker', ordering='mode')
    def display_mode_badge(self, obj):
        if obj.mode == 'HARVEST':
            return format_html(
                '<span style="display:inline-flex; align-items:center; gap:4px; padding:3px 8px; border-radius:6px; background:rgba(6, 182, 212, 0.15); border:1px solid rgba(6, 182, 212, 0.4); color:#22D3EE; font-size:11px; font-weight:700; font-family:monospace;">'
                '🌾 HARVEST</span>'
            )
        return format_html(
            '<span style="display:inline-flex; align-items:center; gap:4px; padding:3px 8px; border-radius:6px; background:rgba(139, 92, 246, 0.15); border:1px solid rgba(139, 92, 246, 0.4); color:#C084FC; font-size:11px; font-weight:700; font-family:monospace;">'
            '⚡ EXTRACT</span>'
        )

    @admin.display(description='Trạng Thái', ordering='status')
    def display_status_badge(self, obj):
        if obj.status == 'SUCCESS':
            return format_html(
                '<span style="display:inline-flex; align-items:center; gap:5px; padding:3px 10px; border-radius:20px; background:rgba(16, 185, 129, 0.15); border:1px solid #10B981; color:#34D399; font-size:11px; font-weight:700; box-shadow: 0 0 10px rgba(16, 185, 129, 0.2);">'
                '<span>✓</span> SUCCESS</span>'
            )
        elif obj.status == 'STARTED':
            return format_html(
                '<span style="display:inline-flex; align-items:center; gap:5px; padding:3px 10px; border-radius:20px; background:rgba(14, 165, 233, 0.15); border:1px solid #0EA5E9; color:#38BDF8; font-size:11px; font-weight:700; box-shadow: 0 0 10px rgba(14, 165, 233, 0.3);">'
                '<span style="display:inline-block; animation: spin 1.2s linear infinite;">⏳</span> RUNNING</span>'
            )
        else:
            return format_html(
                '<span style="display:inline-flex; align-items:center; gap:5px; padding:3px 10px; border-radius:20px; background:rgba(244, 63, 94, 0.15); border:1px solid #F43F5E; color:#FB7185; font-size:11px; font-weight:700; box-shadow: 0 0 10px rgba(244, 63, 94, 0.3);">'
                '<span>⚠️</span> FAILED</span>'
            )

    @admin.display(description='Lượt Hôm Nay')
    def display_daily_runs(self, obj):
        return format_html(
            '<span title="Lượt thứ {} trên định mức {} lượt cấu hình cho ngày hôm nay" style="font-family:monospace; font-weight:700; color:#CBD5E1; font-size:12px; cursor:help;">{}/{}</span>',
            obj.run_number, obj.configured_runs, obj.run_number, obj.configured_runs
        )

    @admin.display(description='Thời Lượng')
    def display_duration(self, obj):
        color = '#38BDF8' if obj.status == 'STARTED' else '#94A3B8'
        return format_html(
            '<span style="font-family:monospace; font-weight:600; color:{}; font-size:12px;">{}</span>',
            color, obj.duration_display
        )

    @admin.display(description='Sản Lượng', ordering='items_count')
    def display_items_count(self, obj):
        if obj.items_count > 0:
            return format_html(
                '<span style="font-weight:800; color:#34D399; font-size:12px;">+{} items</span>',
                obj.items_count
            )
        return format_html('<span style="color:#64748B; font-size:12px;">0 items</span>')

    @admin.display(description='Bắt đầu', ordering='started_at')
    def display_started_at(self, obj):
        return format_html(
            '<span style="font-family:monospace; color:#CBD5E1; font-size:12px;">{}</span>',
            timezone.localtime(obj.started_at).strftime('%H:%M:%S %d/%m') if obj.started_at else '-'
        )

    @admin.display(description='Chi Tiết Lỗi & Tracking')
    def display_error_tracker(self, obj):
        if obj.status == 'FAILED' or obj.error_message:
            short_err = (obj.error_message or 'Lỗi không xác định')[:45] + ('...' if len(obj.error_message or '') > 45 else '')
            clean_err = (obj.error_message or '').replace('`', "'").replace('\\', '\\\\')
            return format_html(
                '<button type="button" class="dd-btn-inspect-error" onclick="openLogModal(\'{}\', \'{}\', \'{}\', \'{}\', \'{}\', `{}`)" style="display:inline-flex; align-items:center; gap:6px; padding:4px 10px; border-radius:6px; background:rgba(244,63,94,0.15); border:1px solid rgba(244,63,94,0.4); color:#FB7185; font-size:11px; font-weight:700; cursor:pointer;" title="Bấm để xem full stacktrace và dùng DeepSeek V4 phân tích">'
                '<span>⚠️</span> <span>{}</span>'
                '</button>',
                obj.id, obj.domain, obj.mode, obj.run_date, obj.duration_display, clean_err, short_err
            )
        return format_html('<span style="color:#10B981; font-size:11px; font-weight:600;">✓ Sạch sẽ (0 lỗi)</span>')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(JobLink)
class JobLinkAdmin(DateRangeFilterAdmin):
    change_list_template = 'admin/app_dashboard/joblink/change_list.html'
    list_display = (
        'display_url_preview',
        'display_domain_badge',
        'display_keyword',
        'display_status_badge',
        'display_tried_count',
        'display_created_at',
        'display_actions',
    )
    list_filter = ('status', 'domain', 'keyword')
    search_fields = ('url', 'keyword')
    date_field = 'created_at'
    search_placeholder = 'Tìm kiếm URL hoặc từ khóa...'
    date_filter_label = 'Ngày tạo'

    def changelist_view(self, request, extra_context=None):
        total_links = JobLink.objects.count()
        success_links = JobLink.objects.filter(status='SUCCESS').count()
        pending_links = JobLink.objects.filter(status='PENDING').count()
        failed_links = JobLink.objects.filter(status='FAILED').count()
        processing_links = JobLink.objects.filter(status='PROCESSING').count()

        extra_context = extra_context or {}
        extra_context.update({
            'total_links': total_links,
            'success_links': success_links,
            'pending_links': pending_links,
            'failed_links': failed_links,
            'processing_links': processing_links,
        })
        return super().changelist_view(request, extra_context=extra_context)

    @admin.display(description='URL Công việc', ordering='url')
    def display_url_preview(self, obj):
        short = obj.url.split('?')[0].replace('https://', '').replace('http://', '')
        return format_html(
            '<div style="max-width:340px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;" title="{}">'
            '<a href="{}" target="_blank" style="color:#38BDF8; font-weight:600; font-size:12px; text-decoration:none; font-family:monospace;">{} <span style="font-size:10px;">↗</span></a>'
            '</div>',
            obj.url, obj.url, short
        )

    @admin.display(description='Domain', ordering='domain')
    def display_domain_badge(self, obj):
        colors = {
            'topcv': ('#10B981', 'TopCV', 'rgba(16, 185, 129, 0.15)'),
            'vnworks': ('#0284C7', 'VietnamWorks', 'rgba(2, 132, 199, 0.15)'),
            'itviec': ('#EF4444', 'ITviec', 'rgba(239, 68, 68, 0.15)'),
            'topdev': ('#F59E0B', 'TopDev', 'rgba(245, 158, 11, 0.15)'),
            'linkedin': ('#3B82F6', 'LinkedIn', 'rgba(59, 130, 246, 0.15)'),
        }
        color, name, bg = colors.get(obj.domain.lower(), ('#94A3B8', obj.domain.upper(), 'rgba(148, 163, 184, 0.15)'))
        return format_html(
            '<span style="display:inline-flex; align-items:center; gap:5px; padding:2px 8px; border-radius:6px; background:{}; border:1px solid {}; font-weight:700; font-size:11px; color:#FFFFFF;">'
            '<span style="width:6px; height:6px; border-radius:50%; background:{};"></span>'
            '<span>{}</span>'
            '</span>',
            bg, color, color, name
        )

    @admin.display(description='Từ khóa', ordering='keyword')
    def display_keyword(self, obj):
        return format_html(
            '<span style="padding:2px 8px; border-radius:4px; background:#1E293B; color:#CBD5E1; font-size:11px; font-weight:600;">{}</span>',
            obj.keyword
        )

    @admin.display(description='Trạng Thái', ordering='status')
    def display_status_badge(self, obj):
        if obj.status == 'SUCCESS':
            return format_html(
                '<span style="display:inline-flex; align-items:center; gap:4px; padding:2px 8px; border-radius:12px; background:rgba(16, 185, 129, 0.15); border:1px solid #10B981; color:#34D399; font-size:11px; font-weight:700;">'
                '<span>✓</span> SUCCESS</span>'
            )
        elif obj.status == 'PENDING':
            return format_html(
                '<span style="display:inline-flex; align-items:center; gap:4px; padding:2px 8px; border-radius:12px; background:rgba(245, 158, 11, 0.15); border:1px solid #F59E0B; color:#FBBF24; font-size:11px; font-weight:700;">'
                '<span>⏳</span> PENDING</span>'
            )
        elif obj.status == 'PROCESSING':
            return format_html(
                '<span class="dd-pulse-badge" style="display:inline-flex; align-items:center; gap:4px; padding:2px 8px; border-radius:12px; background:rgba(14, 165, 233, 0.15); border:1px solid #0EA5E9; color:#38BDF8; font-size:11px; font-weight:700;">'
                '<span style="display:inline-block; animation: spin 1.2s linear infinite;">⏳</span> RUNNING</span>'
            )
        else:
            return format_html(
                '<span style="display:inline-flex; align-items:center; gap:4px; padding:2px 8px; border-radius:12px; background:rgba(244, 63, 94, 0.15); border:1px solid #F43F5E; color:#FB7185; font-size:11px; font-weight:700;">'
                '<span>⚠️</span> FAILED</span>'
            )

    @admin.display(description='Thử', ordering='tried_count')
    def display_tried_count(self, obj):
        color = '#FB7185' if obj.tried_count >= 2 else ('#FBBF24' if obj.tried_count == 1 else '#64748B')
        return format_html(
            '<span style="font-family:monospace; font-weight:700; color:{}; font-size:12px;">{} lần</span>',
            color, obj.tried_count
        )

    @admin.display(description='Ngày tạo', ordering='created_at')
    def display_created_at(self, obj):
        return format_html(
            '<span style="font-family:monospace; color:#94A3B8; font-size:12px;">{}</span>',
            timezone.localtime(obj.created_at).strftime('%H:%M %d/%m') if obj.created_at else '-'
        )

    @admin.display(description='Hành Động')
    def display_actions(self, obj):
        if obj.status == 'FAILED':
            return format_html(
                '<button type="button" onclick="requeueLink({})" class="dd-mini-btn-amber" style="cursor:pointer; padding:3px 8px; font-size:11px; border-radius:6px; background:rgba(245,158,11,0.15); border:1px solid #F59E0B; color:#FBBF24; font-weight:700;">'
                '🔄 Re-queue'
                '</button>',
                obj.id
            )
        elif obj.status == 'PENDING':
            return format_html(
                '<button type="button" onclick="triggerManualExtractDomain(\'{}\')" class="dd-mini-btn-sky" style="cursor:pointer; padding:3px 8px; font-size:11px; border-radius:6px; background:rgba(14,165,233,0.15); border:1px solid #0EA5E9; color:#38BDF8; font-weight:700;">'
                '⚡ Extract'
                '</button>',
                obj.domain
            )
        elif obj.status == 'SUCCESS':
            return format_html(
                '<span style="color:#10B981; font-size:11px; font-weight:600;">✓ Hoàn tất</span>'
            )
        return format_html('<span style="color:#64748B; font-size:11px;">--</span>')


@admin.register(JobDetail)
class JobDetailAdmin(DateRangeFilterAdmin):
    change_list_template = 'admin/app_dashboard/jobdetail/change_list.html'
    list_display = (
        'display_title',
        'display_company',
        'display_salary_badge',
        'display_location',
        'display_scraped_at',
        'display_inspect_btn',
    )
    search_fields = ('title', 'company_name', 'location', 'job_url')
    date_field = 'scraped_at'
    search_placeholder = 'Tìm tiêu đề, công ty, địa điểm hoặc URL...'
    date_filter_label = 'Ngày cào'

    def changelist_view(self, request, extra_context=None):
        today = timezone.localdate()
        total_jobs = JobDetail.objects.count()
        today_jobs = JobDetail.objects.filter(scraped_at__date=today).count()
        has_salary_jobs = JobDetail.objects.exclude(salary__in=['', 'Thoả thuận', 'Thỏa thuận', 'Thương lượng', None]).count()

        extra_context = extra_context or {}
        extra_context.update({
            'total_jobs': total_jobs,
            'today_jobs': today_jobs,
            'has_salary_jobs': has_salary_jobs,
            'active_portals': 5,
        })
        return super().changelist_view(request, extra_context=extra_context)

    @admin.display(description='Tiêu đề công việc', ordering='title')
    def display_title(self, obj):
        title = obj.title or f'Job #{obj.id}'
        return format_html(
            '<div style="font-weight:700; color:#FFFFFF; font-size:13px; line-height:1.35; display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; text-overflow:ellipsis; word-break:break-word;" title="{}">'
            '<a href="{}" target="_blank" style="color:#FFFFFF; text-decoration:none;">'
            '{} <span style="color:#38BDF8; font-size:11px;">↗</span>'
            '</a>'
            '</div>',
            title, obj.job_url, title
        )

    @admin.display(description='Công ty', ordering='company_name')
    def display_company(self, obj):
        company = obj.company_name or 'N/A'
        if obj.company_url:
            return format_html(
                '<a href="{}" target="_blank" title="{}" style="color:#94A3B8; font-size:12px; font-weight:600; text-decoration:none; display:block; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">{}</a>',
                obj.company_url, company, company
            )
        return format_html('<span title="{}" style="color:#94A3B8; font-size:12px; font-weight:600; display:block; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">{}</span>', company, company)

    @admin.display(description='Mức Lương', ordering='salary')
    def display_salary_badge(self, obj):
        sal = (obj.salary or '').strip()
        if not sal or sal in ['Thoả thuận', 'Thỏa thuận', 'Thương lượng']:
            return format_html('<span style="color:#64748B; font-size:11px; font-weight:600; white-space:nowrap;">Thoả thuận</span>')
        return format_html(
            '<span style="padding:2px 8px; border-radius:6px; background:rgba(16,185,129,0.15); border:1px solid #10B981; color:#34D399; font-size:11px; font-weight:800; white-space:nowrap; display:inline-block;">{}</span>',
            sal
        )

    @admin.display(description='Địa Điểm', ordering='location')
    def display_location(self, obj):
        loc = obj.location or 'N/A'
        return format_html('<span title="{}" style="color:#CBD5E1; font-size:12px; display:block; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">{}</span>', loc, loc)

    @admin.display(description='Thời Gian Cào', ordering='scraped_at')
    def display_scraped_at(self, obj):
        return format_html(
            '<span style="font-family:monospace; color:#94A3B8; font-size:11px; white-space:nowrap;">{}</span>',
            timezone.localtime(obj.scraped_at).strftime('%H:%M %d/%m') if obj.scraped_at else '-'
        )

    @admin.display(description='Xem JD')
    def display_inspect_btn(self, obj):
        return format_html(
            '<button type="button" onclick="openJobDetailModal({})" class="dd-btn-purple" style="padding:3px 8px; font-size:11px; height:24px; border-radius:6px; cursor:pointer; white-space:nowrap;" title="Đọc toàn văn JD và dùng DeepSeek V4 phân tích kỹ năng">'
            '<span>🔍 Đọc JD</span>'
            '</button>',
            obj.id
        )


