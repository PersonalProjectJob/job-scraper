import os


def setup_django():
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'core.settings')
    import django
    django.setup()


def ensure_saramin():
    """Add the source once, keeping existing switches and operator limits intact."""
    from app_dashboard.models import TargetDomain

    limits = (
        'harvest_runs_per_day', 'extract_runs_per_day', 'job_read_time_seconds',
        'max_pages_per_keyword', 'max_jobs_per_keyword', 'extract_batch_size',
        'request_delay_min_seconds', 'request_delay_max_seconds',
    )
    defaults = TargetDomain.objects.filter(name='topdev').values(*limits).first() or {}
    defaults['is_proxy_enabled'] = False
    return TargetDomain.objects.get_or_create(name='saramin', defaults=defaults)


if __name__ == "__main__":
    setup_django()
    from app_dashboard.models import TargetDomain, Keyword
    
    print("Seeding initial TargetDomain...")
    topcv, _ = TargetDomain.objects.get_or_create(name='topcv', defaults={'is_active': True})
    vnworks, _ = TargetDomain.objects.get_or_create(name='vnworks', defaults={'is_active': False})
    linkedin, _ = TargetDomain.objects.get_or_create(
        name='linkedin',
        defaults={
            'is_active': False,
            'is_extract_enabled': False,
            'search_locations': ['Vietnam'],
        },
    )
    # Register optional sources without enabling extra crawls on existing installations.
    for name in ('itviec', 'topdev'):
        TargetDomain.objects.get_or_create(name=name, defaults={'is_active': False, 'is_proxy_enabled': False})
    saramin, _ = ensure_saramin()
    print(f"Saramin Vietnam active: {saramin.is_active}")
    print(f"TopCV active: {topcv.is_active}, VNWorks active: {vnworks.is_active}, LinkedIn active: {linkedin.is_active}")
    
    print("Seeding initial Keyword...")
    kw, _ = Keyword.objects.get_or_create(name='python developer', defaults={'is_active': True})
    print(f"Keyword active: {kw.is_active}")
    print("Done seeding!")
