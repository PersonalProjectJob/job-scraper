import os
import sys
from pathlib import Path

# CRITICAL: Prepend /app and project root to sys.path so 'core' and all modules can be imported
# regardless of whether the script is invoked from /app or elsewhere.
BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))
if '/app' not in sys.path:
    sys.path.insert(0, '/app')

import argparse
import asyncio
import json
import random
import shutil
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from threading import Timer


STORAGE_RETENTION_DAYS = 3
EXTRACT_BATCH_TIMEOUT_SECONDS = 600
EXTRACT_CANCEL_GRACE_SECONDS = 20


def env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        print(f"Invalid integer value for {name}={value!r}. Using default={default}.")
        return default


def exit_stalled_extractor(domain: str) -> None:
    print(f"Extractor batch for {domain} did not stop after its deadline. Exiting for supervisor restart.", flush=True)
    os._exit(124)


@contextmanager
def extract_batch_watchdog(domain: str, timeout_seconds: int):
    watchdog = Timer(timeout_seconds + EXTRACT_CANCEL_GRACE_SECONDS, exit_stalled_extractor, args=(domain,))
    watchdog.daemon = True
    watchdog.start()
    try:
        yield
    finally:
        watchdog.cancel()


async def extract_with_deadline(extractor, batch_size: int, timeout_seconds: int) -> int:
    batch = asyncio.create_task(extractor.extract(batch_size=batch_size))
    try:
        done, _ = await asyncio.wait((batch,), timeout=timeout_seconds)
        if batch in done:
            return batch.result()

        message = f"Extractor batch for {extractor.domain} exceeded {timeout_seconds}s."
        print(message, flush=True)
        batch.cancel()
        await asyncio.gather(batch, return_exceptions=True)
        raise TimeoutError(message)
    except asyncio.CancelledError:
        batch.cancel()
        await asyncio.gather(batch, return_exceptions=True)
        raise


def recover_interrupted_extract_batch(claim_file: Path) -> None:
    from django.db import transaction
    from scrapers.extractors.base import fail_owned_batch_links
    from scrapers.utils.crawl_errors import make_crawl_error
    from scrapers.utils.run_log import finish_extract_claims

    claim = json.loads(claim_file.read_text(encoding='utf-8'))
    claimed_at = datetime.fromisoformat(claim['claimed_at'])
    with transaction.atomic():
        count = fail_owned_batch_links(claimed_at, claim['attempts'])
        finish_extract_claims(int(claim_file.stem), claimed_at, claim['attempts'],
                              fatal=make_crawl_error('batch', kind='BATCH_INTERRUPTED'))
    claim_file.unlink()
    print(f"Recovered {count} unfinished links from interrupted extract run {claim_file.stem}.")


def build_harvest_storage_dir(base_storage_dir: str | None, run_info) -> str:
    base_dir = base_storage_dir or os.getenv('CRAWLEE_STORAGE_DIR') or os.path.join('.', 'storage', 'harvest')
    domain = str(run_info.domain).replace('/', '_').replace('\\', '_')
    run_date = str(run_info.run_date).replace('/', '-').replace('\\', '-')
    run_name = f"run-{int(run_info.run_number)}-{int(run_info.log_id)}"
    return os.path.join(base_dir, domain, run_date, run_name)


def cleanup_daily_storage(base_storage_dir: str, current_run_date: str, retention_days: int = STORAGE_RETENTION_DAYS) -> None:
    if retention_days <= 0 or not os.path.isdir(base_storage_dir):
        return

    try:
        current_date = date.fromisoformat(str(current_run_date))
    except ValueError:
        print(f"Skip Crawlee storage cleanup: invalid current date {current_run_date!r}.")
        return

    cutoff_date = current_date - timedelta(days=retention_days - 1)
    deleted_count = 0

    for domain_name in os.listdir(base_storage_dir):
        domain_path = os.path.join(base_storage_dir, domain_name)
        if not os.path.isdir(domain_path):
            continue

        for day_name in os.listdir(domain_path):
            day_path = os.path.join(domain_path, day_name)
            if not os.path.isdir(day_path):
                continue
            try:
                folder_date = date.fromisoformat(day_name)
            except ValueError:
                continue

            if folder_date < cutoff_date:
                try:
                    shutil.rmtree(day_path)
                    deleted_count += 1
                except Exception as exc:
                    print(f"Failed to remove expired Crawlee storage {day_path}: {exc}")

    if deleted_count > 0:
        print(
            f"Cleaned up {deleted_count} expired Crawlee storage date dir(s) "
            f"under {base_storage_dir} older than {cutoff_date.isoformat()}."
        )


def main():
    parser = argparse.ArgumentParser(description="Multi-domain crawler cluster runner")
    parser.add_argument('--mode', choices=['harvest', 'extract'], required=True, help="Chế độ chạy: harvest (tìm link) hoặc extract (bóc tách chi tiết)")
    parser.add_argument('--domain', help="Chạy đơn lẻ một domain (ví dụ: topcv, itviec, vnworks, topdev, saramin, linkedin)")
    parser.add_argument('--daemon', action='store_true', default=True, help="Chạy chế độ daemon liên tục theo chu kỳ thay vì chạy một lần")
    parser.add_argument('--once', dest='daemon', action='store_false', help="Chạy đúng một chu kỳ rồi thoát")
    parser.add_argument('--force', action='store_true', default=False, help="Bỏ qua giới hạn daily_runs khi kích hoạt thủ công")
    parser.add_argument('--storage-dir', help="Thư mục gốc lưu Crawlee storage theo ngày")
    parser.add_argument('--sample-first', action='store_true',
                        help='Limit the first harvest cycle to one keyword, one page and three new URLs per site.')
    args = parser.parse_args()
    if args.sample_first and args.mode != 'harvest':
        parser.error('--sample-first only applies to harvest')

    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'core.settings')
    import django
    django.setup()

    # Recover durable claims before the generic stale-link watchdog releases them.
    # With Docker init enabled the main worker process no longer runs as PID 1.
    batch_claim_dir = None
    if args.mode == 'extract' and args.daemon and (os.getpid() == 1 or os.getenv('EXTRACT_CLAIM_TRACKING') == '1'):
        batch_claim_dir = Path('/tmp/job-scraper-extractor-claims')
        batch_claim_dir.mkdir(exist_ok=True)
        for claim_file in batch_claim_dir.glob('*.json'):
            recover_interrupted_extract_batch(claim_file)

    # AUTO-RECOVERY WATCHDOG AT WORKER STARTUP
    try:
        from app_dashboard.models import JobLink, DomainRunLog
        from django.utils import timezone
        
        # 1. Recover stale PROCESSING links older than 15 minutes back to PENDING
        stale_cutoff = timezone.now() - timedelta(minutes=15)
        stale_cnt = JobLink.objects.filter(status='PROCESSING', updated_at__lte=stale_cutoff).update(status='PENDING')
        if stale_cnt:
            print(f"[{args.mode.upper()}] Auto-recovered {stale_cnt} stale PROCESSING links back to PENDING.")

        # 2. Mark zombie runs older than 2 hours as FAILED
        zombie_cutoff = timezone.now() - timedelta(hours=2)
        zombie_cnt = DomainRunLog.objects.filter(status='STARTED', started_at__lte=zombie_cutoff).update(
            status='FAILED',
            error_message='Zombie run auto-closed after crash/restart (>2h)',
            finished_at=timezone.now()
        )
        if zombie_cnt:
            print(f"[{args.mode.upper()}] Auto-marked {zombie_cnt} zombie runs as FAILED.")
    except Exception as w_err:
        print(f"Watchdog notice: {w_err}")

    print(f"Starting worker in mode: {args.mode} (daemon={args.daemon})")
    
    import importlib
    
    def get_class_dynamically(module_path, base_class):
        try:
            module = importlib.import_module(module_path)
            for attr_name in dir(module):
                attr = getattr(module, attr_name)
                if isinstance(attr, type) and issubclass(attr, base_class) and attr is not base_class:
                    return attr
        except ModuleNotFoundError:
            pass
        return None

    if args.mode == 'harvest':
        async def run_harvester():
            from app_dashboard.models import TargetDomain, Keyword
            from asgiref.sync import sync_to_async
            from scrapers.harvesters.base import BaseHarvester
            from scrapers.utils.run_log import begin_domain_run, finish_harvest_run, get_domain_run_usage
            from scrapers.utils.crawl_errors import make_crawl_error

            sample = args.sample_first
            harvest_storage_base_dir = args.storage_dir or os.getenv('CRAWLEE_STORAGE_DIR') or os.path.join('.', 'storage', 'harvest')

            while True:
                domains = await sync_to_async(list)(TargetDomain.objects.filter(is_active=True, is_harvest_enabled=True))
                raw_keywords = await sync_to_async(list)(Keyword.objects.filter(is_active=True).order_by('id'))
                vip_names = {
                    'UX/UI Designer', 'Product Designer', 'UX Designer', 'UI Designer',
                    'UI/UX', 'Product Design', 'Interaction Designer', 'Figma', 'Design Lead'
                }
                keywords = sorted(raw_keywords, key=lambda k: 0 if k.name in vip_names else 1)

                if args.domain:
                    domains = [d for d in domains if d.name == args.domain]

                if sample:
                    keywords = keywords[:1]

                for domain in domains:
                    if not domain.max_pages_per_keyword or not domain.max_jobs_per_keyword:
                        print(f"Skip Harvester domain={domain.name}: zero page or job limit.")
                        continue
                    print(f"Scanning domain: {domain.name} (harvest_runs_per_day={domain.harvest_runs_per_day})")
                    module_path = f"scrapers.harvesters.{domain.name}"
                    harvester_class = get_class_dynamically(module_path, BaseHarvester)
                    
                    if harvester_class:
                        run_info = await sync_to_async(begin_domain_run)(domain, 'HARVEST', force=args.force)
                        if not run_info:
                            usage = await sync_to_async(get_domain_run_usage)(domain, 'HARVEST')
                            print(
                                f"Skip Harvester domain={domain.name}: "
                                f"daily_runs={usage.used_runs}/{usage.configured_runs} "
                                f"run_date={usage.run_date}."
                            )
                            continue

                        print(
                            f"Starting Harvester domain={domain.name}: "
                            f"daily_runs={run_info.run_number}/{run_info.configured_runs} "
                            f"run_date={run_info.run_date} started_at={run_info.started_at}."
                        )
                        harvester = None
                        try:
                            cleanup_daily_storage(harvest_storage_base_dir, run_info.run_date)
                            harvest_storage_dir = build_harvest_storage_dir(harvest_storage_base_dir, run_info)
                            os.environ['CRAWLEE_STORAGE_DIR'] = harvest_storage_dir
                            print(f"Using Harvester Crawlee storage: {harvest_storage_dir}")
                            
                            if sample:
                                # Do not persist the reduced limits in TargetDomain.
                                domain.max_pages_per_keyword = min(1, domain.max_pages_per_keyword)
                                domain.max_jobs_per_keyword = min(3, domain.max_jobs_per_keyword)
                                harvester = harvester_class(domain_config=domain, max_requests_per_crawl=1)
                            else:
                                harvester = harvester_class(domain_config=domain)
                            for kw in keywords:
                                await harvester.harvest(kw.name)
                        except Exception as exc:
                            await sync_to_async(finish_harvest_run)(
                                run_info.log_id, harvester, make_crawl_error('batch', exception=exc),
                            )
                            print(f"Harvester domain={domain.name} failed: {type(exc).__name__}")
                        else:
                            await sync_to_async(finish_harvest_run)(run_info.log_id, harvester)
                            print(f"Harvester domain={domain.name} finished: found {harvester.saved_links} new links. "
                                  f"Errors: {sum(harvester.failures.values())}.")
                    else:
                        print(f"Chưa hỗ trợ Harvester cho domain: {domain.name}")
                        
                sample = False
                print("Hoàn thành vòng quét Harvester.")
                if not args.daemon:
                    break

                sleep_min = env_int('HARVEST_LOOP_SLEEP_MIN_SECONDS', 45 * 60)
                sleep_max = env_int('HARVEST_LOOP_SLEEP_MAX_SECONDS', 90 * 60)
                if sleep_min > sleep_max:
                    sleep_min, sleep_max = sleep_max, sleep_min
                sleep_seconds = random.randint(max(1, sleep_min), max(1, sleep_max))
                print(f"Next Harvester cycle starts in {sleep_seconds // 60}m {sleep_seconds % 60}s.")
                await asyncio.sleep(sleep_seconds)
                    
        asyncio.run(run_harvester())
        
    elif args.mode == 'extract':
        async def run_extractor():
            from app_dashboard.models import TargetDomain
            from asgiref.sync import sync_to_async
            from scrapers.extractors.base import BaseExtractor
            from scrapers.utils.crawl_errors import make_crawl_error
            from scrapers.utils.extract_rate_limit import RATE_LIMIT_DOMAINS, eligible_extract_links
            from scrapers.utils.run_log import (
                begin_domain_run, finish_extract_claims, finish_extract_run, get_domain_run_usage,
            )

            extract_storage_base_dir = args.storage_dir or os.getenv('CRAWLEE_STORAGE_DIR') or os.path.join('.', 'storage', 'extract')
            running_tasks = {} # domain_name -> asyncio.Task
            dispatched_once = set()
            max_parallel_domains = max(1, env_int('EXTRACT_MAX_PARALLEL_DOMAINS', 3))
            batch_timeout = max(1, env_int('EXTRACT_BATCH_TIMEOUT_SECONDS', EXTRACT_BATCH_TIMEOUT_SECONDS))
            print(f"Extractor max parallel domains: {max_parallel_domains}; batch timeout: {batch_timeout}s")

            async def finish_extractor_batch(extractor, batch_size, run_info):
                try:
                    await extract_with_deadline(extractor, batch_size, batch_timeout)
                    await extractor.finish_rate_limit_wait()
                except asyncio.CancelledError:
                    failure = make_crawl_error('batch', kind='BATCH_INTERRUPTED')
                    await extractor.fail_unfinished_batch_links(failure)
                    await extractor.finish_rate_limit_wait()
                    await sync_to_async(finish_extract_run)(run_info.log_id, extractor, failure)
                    if extractor.batch_claim_file:
                        extractor.batch_claim_file.unlink(missing_ok=True)
                    raise
                except Exception as exc:
                    kind = 'BATCH_TIMEOUT' if isinstance(exc, TimeoutError) else 'EXTRACTION_ERROR'
                    failure = make_crawl_error('batch', kind=kind)
                    await extractor.fail_unfinished_batch_links(failure)
                    await extractor.finish_rate_limit_wait()
                    await sync_to_async(finish_extract_run)(run_info.log_id, extractor, failure)
                    print(f"Extractor domain={run_info.domain} failed: {type(exc).__name__}")
                else:
                    await sync_to_async(finish_extract_run)(run_info.log_id, extractor)

                if extractor.batch_claim_file:
                    extractor.batch_claim_file.unlink(missing_ok=True)

            async def run_extractor_task(extractor, batch_size, run_info):
                with extract_batch_watchdog(extractor.domain, batch_timeout):
                    await finish_extractor_batch(extractor, batch_size, run_info)

            print("Manager Extractor đã khởi động. Quét liên tục và pacing thông minh.")
            
            while True:
                # 1. Lấy danh sách domain active hiện tại
                active_domains = await sync_to_async(list)(
                    TargetDomain.objects.filter(is_active=True, is_extract_enabled=True)
                )
                
                if args.domain:
                    active_domains = [d for d in active_domains if d.name == args.domain]
                
                active_domain_names = {d.name for d in active_domains}
                
                # 2. Dừng các task không còn active
                domains_to_stop = [name for name in running_tasks.keys() if name not in active_domain_names]
                for name in domains_to_stop:
                    print(f"Domain {name} đã bị vô hiệu hóa. Đang hủy task Extractor...")
                    running_tasks[name].cancel()
                    del running_tasks[name]

                # Dọn dẹp các task đã tự kết thúc
                finished_domains = [name for name, task in running_tasks.items() if task.done()]
                for name in finished_domains:
                    print(f"Task cho domain {name} đã kết thúc.")
                    del running_tasks[name]

                # 3. Khởi động task cho domain mới
                for domain in active_domains:
                    if len(running_tasks) >= max_parallel_domains:
                        break

                    if domain.name not in running_tasks and domain.name not in dispatched_once:
                        if (not args.force or domain.name in RATE_LIMIT_DOMAINS) and not await sync_to_async(
                            lambda: eligible_extract_links(domain.name).exists()
                        )():
                            continue

                        module_path = f"scrapers.extractors.{domain.name}"
                        extractor_class = get_class_dynamically(module_path, BaseExtractor)
                        
                        if extractor_class:
                            run_info = await sync_to_async(begin_domain_run)(
                                domain, 'EXTRACT', force=args.force,
                                extract_lease_seconds=batch_timeout + EXTRACT_CANCEL_GRACE_SECONDS + 45,
                            )
                            if not run_info:
                                if domain.name not in RATE_LIMIT_DOMAINS:
                                    usage = await sync_to_async(get_domain_run_usage)(domain, 'EXTRACT')
                                    print(
                                        f"Skip Extractor domain={domain.name}: "
                                        f"daily_runs={usage.used_runs}/{usage.configured_runs} "
                                        f"run_date={usage.run_date}."
                                    )
                                continue

                            print(
                                f"Starting Extractor domain={domain.name}: "
                                f"daily_runs={run_info.run_number}/{run_info.configured_runs} "
                                f"run_date={run_info.run_date} started_at={run_info.started_at}."
                            )
                            try:
                                cleanup_daily_storage(extract_storage_base_dir, run_info.run_date)
                                extractor = extractor_class(domain_config=domain)
                            except Exception as exc:
                                failure = make_crawl_error('batch', exception=exc)
                                await sync_to_async(finish_extract_claims)(run_info.log_id, None, [], fatal=failure)
                                print(f"Extractor setup failed domain={domain.name}: {type(exc).__name__}")
                                if not args.daemon:
                                    dispatched_once.add(domain.name)
                                continue
                            if batch_claim_dir:
                                extractor.batch_claim_file = batch_claim_dir / f'{run_info.log_id}.json'
                            batch_size = max(1, int(getattr(domain, 'extract_batch_size', 3) or 3))
                            task = asyncio.create_task(run_extractor_task(extractor, batch_size, run_info))
                            running_tasks[domain.name] = task
                            if not args.daemon:
                                dispatched_once.add(domain.name)
                        else:
                            print(f"Chưa hỗ trợ Extractor cho domain: {domain.name}")

                if not args.daemon and len(running_tasks) == 0:
                    break

                # 4. Pacing: Nếu không có task nào đang chạy, nghỉ 10s. Nếu đang có task, nghỉ 5s.
                sleep_sec = 10 if len(running_tasks) == 0 else 5
                await asyncio.sleep(sleep_sec)
                
        asyncio.run(run_extractor())
if __name__ == "__main__":
    main()
