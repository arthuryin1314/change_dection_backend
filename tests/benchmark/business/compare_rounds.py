"""Repeat paired browser rounds in fresh A1 isolation databases."""

from argparse import ArgumentParser
from hashlib import sha256
import json
from pathlib import Path
from subprocess import Popen, run
import sys
from time import monotonic, sleep

from tests.benchmark.business.comparison_manifest import load_comparison_manifest


ROOT = Path(__file__).resolve().parents[3]


def run_arm(args, directory, scenario, count, round_number, order, timing, comparison_key, dispatch):
    server = [sys.executable, '-m', 'tests.benchmark.server', '--directory', str(directory)]
    serve = [*server, '--port', '0', '--accounts', str(count), '--scenario', scenario, '--timing', timing]
    if scenario == 'whole':
        serve.extend(('--before-image', str(args.before_image), '--after-image', str(args.after_image)))
    fixture = directory / 'fixture.json'
    timeout_ms = args.whole_timeout_ms if scenario == 'whole' else args.timeout_ms
    print(f'{scenario} {count} {round_number}/{order} {timing}', flush=True)
    with directory.with_suffix('.server.log').open('x', encoding='utf-8') as log, Popen(
        [*serve, 'serve'], cwd=ROOT, stdout=log, stderr=log,
    ) as backend:
        try:
            limit = monotonic() + 180
            while not fixture.exists() and backend.poll() is None and monotonic() < limit:
                sleep(0.2)
            if not fixture.exists():
                raise RuntimeError('隔离服务未就绪，请查看本轮服务日志')
            browser_command = [
                'node', 'tests/benchmark/business/compare.mjs', '--fixture', str(fixture),
                '--output', str(directory / 'business.json'), '--round', str(round_number),
                '--timing-order', str(order), '--comparison-key', comparison_key, '--python', args.sample_python,
                '--frontend', str(args.frontend), '--port', str(args.frontend_port), '--timeout-ms', str(timeout_ms),
                '--dispatch', dispatch, '--driver-profile', args.driver_profile,
                '--browser-instances', str(args.browser_instances),
            ]
            with directory.with_suffix('.browser.log').open('x', encoding='utf-8') as browser_log:
                result = run(browser_command, cwd=ROOT, stdout=browser_log, stderr=browser_log, check=False)
            print(f'{directory.name} driver exit {result.returncode}', flush=True)
            return result.returncode
        finally:
            if (directory / 'state.json').exists():
                (directory / 'stop').touch()
                backend.wait(timeout=180)
                run([*server, 'check'], cwd=ROOT, check=True)
            elif backend.poll() is None:
                backend.terminate()


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--conditions', nargs='+', required=True, metavar='SCENARIO:CONCURRENCY')
    parser.add_argument('--rounds', type=int, default=2)
    parser.add_argument('--timing-mode', choices=('paired', 'on', 'off'), default='paired')
    parser.add_argument('--dispatch', choices=('auto', 'trusted', 'scheduled'), default='auto')
    parser.add_argument('--driver-profile', choices=('legacy', 'paced'), default='legacy')
    parser.add_argument('--browser-instances', type=int, choices=range(1, 5), default=1)
    parser.add_argument('--frontend', type=Path, default=ROOT.parent / 'change_detection')
    parser.add_argument('--frontend-port', type=int, default=5259)
    parser.add_argument('--sample-python', required=True)
    parser.add_argument('--timeout-ms', type=int, default=90000)
    parser.add_argument('--whole-timeout-ms', type=int, default=180000)
    parser.add_argument('--comparison-manifest', type=Path, required=True)
    parser.add_argument('--before-image', type=Path)
    parser.add_argument('--after-image', type=Path)
    args = parser.parse_args()
    directory = args.directory.resolve()
    args.frontend = args.frontend.resolve(strict=True)
    if (ROOT / '.tmp').resolve() not in directory.parents:
        parser.error('--directory 必须位于后端仓库 .tmp 下')
    if args.rounds < 1 or min(args.timeout_ms, args.whole_timeout_ms) < 1000:
        parser.error('轮数须为正且超时至少为 1000ms')
    conditions = []
    for item in args.conditions:
        scenario, _, count = item.partition(':')
        if scenario not in {'login', 'small', 'whole', 'history'} or not count.isascii() or not count.isdecimal() or not 1 <= int(count) <= 158:
            parser.error(f'无效的业务和人数 {item!r}')
        conditions.append((scenario, int(count)))
    if len(conditions) != len(set(conditions)):
        parser.error('业务和并发人数条件不能重复')
    if args.browser_instances > 1 and (args.driver_profile != 'paced' or
                                      any(count < args.browser_instances for _, count in conditions)):
        parser.error('多 Chrome 实例诊断需要 paced，且每个条件的人数不能少于实例数')
    needs_whole = any(scenario == 'whole' for scenario, _ in conditions)
    if needs_whole:
        if args.before_image is None or args.after_image is None:
            parser.error('whole 场景必须指定两幅完整原图')
        args.before_image = args.before_image.resolve(strict=True)
        args.after_image = args.after_image.resolve(strict=True)

    try:
        manifest = load_comparison_manifest(
            args.comparison_manifest, args.frontend / 'dist/index.html',
            timeout_ms=args.timeout_ms if any(scenario != 'whole' for scenario, _ in conditions) else None,
            whole_timeout_ms=args.whole_timeout_ms,
            whole_images=(args.before_image, args.after_image) if needs_whole else None,
        )
    except (OSError, ValueError) as error:
        parser.error(str(error))
    adjusted = manifest + b'\0driver=paced' if args.driver_profile == 'paced' else manifest
    if args.browser_instances > 1:
        adjusted += f'\0browser-instances={args.browser_instances}'.encode('ascii')
    comparison_key = sha256(adjusted).hexdigest()
    scheduled_key = sha256(adjusted + b'\0dispatch=scheduled').hexdigest()
    directory.mkdir(parents=True, exist_ok=False)
    (directory / 'comparison-manifest.json').write_bytes(manifest)
    planned = []
    for scenario, count in conditions:
        dispatch = args.dispatch if args.dispatch != 'auto' else 'scheduled' if count == 158 else 'trusted'
        planned.extend({'scenario': scenario, 'concurrency': count, 'round': round_number, 'dispatch': dispatch,
                        'driverProfile': args.driver_profile, 'browserInstances': args.browser_instances}
                       for round_number in range(1, args.rounds + 1))
    plan = {'rounds': planned} if args.timing_mode == 'paired' else {
        'baselineRuns': [{**condition, 'timing': args.timing_mode} for condition in planned],
    }
    (directory / 'plan.json').write_text(json.dumps(plan, indent=2) + '\n', encoding='utf-8')
    statuses = []
    for condition in planned:
        scenario, count, round_number, dispatch = (condition[key] for key in ('scenario', 'concurrency', 'round', 'dispatch'))
        key = scheduled_key if dispatch == 'scheduled' else comparison_key
        if args.timing_mode == 'paired':
            arms = ('off', 'on') if round_number % 2 else ('on', 'off')
        else:
            arms = (args.timing_mode,)
        for order, timing in enumerate(arms, 1):
            arm = directory / f'{scenario}-{count:03d}-{round_number:02d}-{order}-{timing}'
            try:
                code = run_arm(args, arm, scenario, count, round_number, order, timing, key, dispatch)
            except RuntimeError as error:
                print(error, file=sys.stderr, flush=True)
                code = 1
            statuses.append({**condition, 'timing': timing, 'timingOrder': order, 'exitCode': code, 'directory': arm.name})
            pending = directory / 'statuses.writing'
            pending.write_text(json.dumps(statuses, indent=2) + '\n', encoding='utf-8')
            pending.replace(directory / 'statuses.json')
    return int(any(status['exitCode'] != 0 for status in statuses))


if __name__ == '__main__':
    raise SystemExit(main())
