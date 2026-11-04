from django.contrib import admin
from django.urls import path
from django.shortcuts import redirect
from app_dashboard import views

urlpatterns = [
    path('', lambda req: redirect('/admin/', permanent=False)),
    path('login', lambda req: redirect('/admin/login/', permanent=False)),
    path('login/', lambda req: redirect('/admin/login/', permanent=False)),
    path('dashboard', lambda req: redirect('/admin/', permanent=False)),
    path('dashboard/', lambda req: redirect('/admin/', permanent=False)),
    path('admin/crawler', lambda req: redirect('/admin/', permanent=False)),
    path('admin/crawler/', lambda req: redirect('/admin/', permanent=False)),
    path('admin/requeue-failed/', views.requeue_failed_view, name='requeue_failed'),
    path('api/crawler/requeue/', views.requeue_failed_ajax, name='requeue_failed_ajax'),
    path('api/crawler/toggle-domain/', views.toggle_domain_field, name='toggle_domain_field'),
    path('api/crawler/trigger/harvest/', views.trigger_manual_harvest, name='trigger_manual_harvest'),
    path('api/crawler/trigger/extract/', views.trigger_manual_extract, name='trigger_manual_extract'),
    path('api/crawler/autofix/', views.autofix_crawler_cluster, name='autofix_crawler_cluster'),
    path('api/crawler/ai/diagnose/', views.ai_diagnose_logs, name='ai_diagnose_logs'),
    path('api/crawler/ai/parse-jd/', views.ai_parse_jd, name='ai_parse_jd'),
    path('api/crawler/stats/', views.crawler_api_stats, name='crawler_api_stats'),
    path('api/crawler/job-detail/<int:job_id>/', views.get_job_detail_json, name='get_job_detail_json'),
    path('api/crawler/requeue-link/<int:link_id>/', views.requeue_single_link, name='requeue_single_link'),
        path('api/crawler/errors/stream/', views.api_error_stream, name='api_error_stream'),
    path('api/crawler/errors/ai-diagnose/', views.api_ai_diagnose_bugs, name='api_ai_diagnose_bugs'),
    path('api/crawler/errors/send-telegram/', views.trigger_send_error_report_telegram, name='trigger_send_error_report_telegram'),
    path('api/crawler/keyword/add/', views.add_keyword_ajax, name='add_keyword_ajax'),
    path('api/crawler/keyword/toggle/', views.toggle_keyword_ajax, name='toggle_keyword_ajax'),
    path('api/crawler/keyword/delete/', views.delete_keyword_ajax, name='delete_keyword_ajax'),
    path('admin/', admin.site.urls),
]
