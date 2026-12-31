#!/usr/bin/env python3
"""Renew one reviewed Arrmada IPA using the existing home-server signer."""
import argparse
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import plistlib
import pwd
import re
import shutil
import subprocess
import tempfile
import urllib.request
import zipfile

import inspect_package as verifier
from morning_probe import HAClient, ProbeError, calendar_guard
from renew_signing import atomic_json, is_night, quiet_hours

WORK = Path(os.environ.get('STATE_DIRECTORY', '/var/lib/arrmada-renewal'))
STATE = WORK / 'status.json'
CONFIG = Path(os.environ.get('ARRMADA_RENEWAL_CONFIG', '/etc/arrmada-renewal.json'))
RENEW_BEFORE = timedelta(hours=120)
# A stale "in use" receipt must not hold the renewal until the app can no longer open.
NIGHT_OVERRIDE = timedelta(hours=72)
ALWAYS_OVERRIDE = timedelta(hours=24)
ALERT_BEFORE = timedelta(hours=24)
NETWORK_ERROR = re.compile(r'error sending request|error trying to connect|operation timed out|dns error'
                           r'|connection (?:refused|reset)|anisette server returned HTTP 5\d\d', re.I)
REFUSAL = re.compile(r'\b(?:401|403|429)\b|too many|locked|password|credential|unauthori[sz]ed|forbidden', re.I)


class Deferred(Exception):
    """The next scheduled check can proceed when the phone becomes available."""


class SigningRetry(Deferred):
    """The network failed before Apple answered. Try again after a growing pause."""


class SigningFailed(Exception):
    """Stop Apple attempts until an operator checks the private signer log."""


def check_calendar(client):
    try:
        calendar_guard(client)
    except ProbeError as error:
        if str(error) in {f'Home Assistant returned HTTP {code}.' for code in (401, 403, 429)}:
            raise SigningFailed(str(error)) from error
        raise


def digest(path):
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def now():
    return datetime.now(timezone.utc)


def configuration():
    config = json.loads(CONFIG.read_text())
    verifier.BUNDLE = config['bundle_id']
    verifier.TEAM = config['team_id']
    verifier.UDID = config['udid']
    verifier.PLATFORM = 'iOS'
    return config


def package_info(ipa):
    with zipfile.ZipFile(ipa) as archive:
        name, = (p for p in archive.namelist() if p.startswith('Payload/') and p.count('/') == 2
                 and p.endswith('.app/Info.plist'))
        info = plistlib.loads(archive.read(name))
        if info['CFBundleDisplayName'] != 'Arrmada':
            raise ValueError('Unexpected app name')
        executable = name.removesuffix('Info.plist') + info['CFBundleExecutable']
        parts = verifier.signature_parts(archive.read(executable))
        return info['CFBundleVersion'], plistlib.loads(parts[5][8:])


def api(config, route):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(config['signer_api'].rstrip('/') + '/' + route, timeout=8) as response:
        raw = response.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError('Signer response exceeded limit')
    return json.loads(raw)['data']


def phone(config, upgrade=None):
    paired = [d for d in api(config, 'devices') if d.get('udid') == config['udid'] and d.get('status') == 'paired']
    if len(paired) != 1 or not paired[0].get('port'):
        raise Deferred('Paired iPhone is unavailable')
    address, port = paired[0]['ip'], int(paired[0]['port'])
    if not ipaddress.ip_address(address).is_private or not 1 <= port <= 65535:
        raise ValueError('Unexpected paired iPhone address')
    identity = config['udid'], config['bundle_id']
    pairing = Path(config['pairing_directory']) / (identity[0] + '.plist')
    result = subprocess.run(
        [config['device_helper'], 'upgrade' if upgrade else 'inventory', address, str(port), str(pairing), config['pairing_host'],
         *identity, *(upgrade or ())], capture_output=True, timeout=180 if upgrade else 55,
    )
    if result.returncode:
        (WORK / 'device-error.log').write_bytes(result.stderr[-4096:])
        if upgrade and result.returncode == 3:
            return None  # The device acknowledged the update. Verify via a fresh connection.
        if not upgrade or result.returncode == 1:
            raise Deferred('iPhone inventory or its background state is unavailable')
        raise ValueError('iPhone did not confirm the upgrade')
    data = json.loads(result.stdout)
    if (data.get('udid'), data.get('bundle_id')) != identity or not all(
            data.get(key) for key in ('build_version', 'bundle_path', 'container_path', 'preferences_sha256')
    ):
        raise ValueError('Incomplete iPhone inventory')
    return data


def network_failure(log):
    """Only the signer's final error counts, and any sign of a refusal keeps the job stopped."""
    errors = [line for line in log.splitlines() if line.startswith('Error:')]
    return bool(errors and NETWORK_ERROR.search(errors[-1]) and not REFUSAL.search(errors[-1]))


def schedule_retry(state):
    failures = state.get('signing_retry', {}).get('failures', 0) + 1
    pause = timedelta(hours=min(3 * 2 ** (failures - 1), 12))
    state['signing_retry'] = {'failures': failures, 'after': (now() + pause).isoformat()}


def sign(ipa, config):
    accounts = api(config, 'accounts')
    matches = [a for a in accounts.values() if a.get('team_id') == config['team_id']]
    if len(matches) != 1:
        raise SigningFailed('Expected Apple signing account is unavailable')
    user = pwd.getpwnam(config['signer_user'])
    signer = Path(config['signer_home'])
    with tempfile.TemporaryDirectory(prefix='arrmada-', dir=signer/'renewal') as folder:
        directory = Path(folder)
        os.chown(directory, user.pw_uid, user.pw_gid)
        source, target = directory/'release.ipa', directory/'candidate.ipa'
        shutil.copyfile(ipa, source)
        os.chown(source, user.pw_uid, user.pw_gid)
        with (WORK/'signing.log').open('w') as log:
            try:
                result = subprocess.run(
                    ['/usr/sbin/runuser', '-u', user.pw_name, '--', '/usr/bin/env', 'HOME=' + str(signer),
                     config['signer_executable'], 'sign', '--apple-id', '-u', matches[0]['email'],
                     '--udid', config['udid'], '--custom-identifier', config['bundle_id'],
                     '--custom-name', 'Arrmada', '-p', str(source), '-o', str(target)],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, timeout=240,
                )
            except subprocess.TimeoutExpired as error:
                raise SigningFailed('Apple signing timed out. Inspect signing.log before resuming') from error
        if result.returncode:
            if network_failure((WORK/'signing.log').read_text(errors='replace')):
                raise SigningRetry('Signing could not reach the network')
            raise SigningFailed('Apple signing failed. Inspect signing.log before resuming')
        temporary = WORK/'candidate.tmp'
        with os.fdopen(os.open(target, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as signed, temporary.open('wb') as output:
            shutil.copyfileobj(signed, output)
        temporary.replace(WORK/'candidate.ipa')
    return WORK/'candidate.ipa'


def same_install(left, right):
    return all(left[key] == right[key] for key in ('build_version', 'bundle_path', 'container_path'))


def background_guard(installed, expiry):
    """Return whether the upgrade has to ignore the receipt because expiry is close."""
    receipt = installed.get('lifecycle') or {}
    if receipt.get('build') == installed['build_version'] and receipt.get('backgrounded') is True:
        return False
    left = expiry - now()
    if left <= ALWAYS_OVERRIDE or left <= NIGHT_OVERRIDE and is_night(now()):
        return True
    raise Deferred('Arrmada last reported being in use. Waiting for it to close, or for the override near expiry')


def stage(ipa, mac_inventory, state, config):
    if state.get('pending') or state.get('signing_blocked'):
        raise ValueError('Resolve the previous renewal before staging a different release')
    build, entitlements = package_info(ipa)
    allowed = f"{config['team_id']}.{config['bundle_id']}"
    if (entitlements.get('application-identifier') != allowed
            or verifier.effective_entitlements(entitlements)['keychain-access-groups'] != config['keychain_groups']
            or state and verifier.effective_entitlements(state['manifest']['entitlements'])
            != verifier.effective_entitlements(entitlements)):
        raise ValueError('Unexpected Arrmada or Keychain identity')
    manifest = {'build_version': build, 'entitlements': entitlements, 'sha256': digest(ipa)}
    frozen = WORK / (manifest['sha256'] + '.ipa')
    shutil.copyfile(ipa, frozen)
    meta = verifier.inspect_package(frozen, manifest, Path(config['apple_roots']))
    independent = json.loads(mac_inventory.read_text())
    app, = independent['result']['apps']
    installed = phone(config)
    if (independent['info']['outcome'] != 'success' or app['bundleIdentifier'] != config['bundle_id']
            or app['bundleVersion'] != build or installed['build_version'] != build
            or app['url'].removeprefix('file://').rstrip('/') != installed['bundle_path']):
        raise ValueError('The reviewed release does not match both iPhone inventories')
    atomic_json(STATE, dict(manifest=manifest, installed=installed, **meta, last_result='staged'))


def renew(state, config, dry_run):
    if state.get('signing_blocked'):
        raise SigningFailed(state['signing_blocked'])
    expiry = datetime.fromisoformat(state['expires_at'])
    if not dry_run and not state.get('pending') and expiry - now() > RENEW_BEFORE:
        return 'not_due'
    retry = state.get('signing_retry')
    if not dry_run and retry and now() < datetime.fromisoformat(retry['after']):
        return 'waiting_to_retry_signing'
    if not dry_run:
        # Use the same calendar protection as the existing iPhone renewal.
        client = HAClient(Path(config['calendar_token_file']).read_text().strip())
        check_calendar(client)
    manifest = state['manifest']
    ipa = WORK / (manifest['sha256'] + '.ipa')
    if digest(ipa) != manifest['sha256']:
        raise ValueError('The staged release changed')
    installed = phone(config)
    if state.get('pending'):
        previous = state['pending']['previous']
        if (not same_install(previous, installed)
                or previous['preferences_sha256'] != installed['preferences_sha256']):
            raise ValueError('Previous upgrade changed the installation. Reconcile it before continuing')
        if not dry_run:
            state.pop('pending')
            atomic_json(STATE, state)
    if not same_install(state['installed'], installed):
        raise ValueError('The installed release changed. Stage the reviewed package first')
    background_guard(installed, expiry)
    if dry_run:
        return 'ready'
    package = WORK/'candidate.ipa'
    candidate = state.get('candidate')
    if not candidate or not package.exists() or candidate['sha256'] != digest(package) or (
            datetime.fromisoformat(candidate['meta']['expires_at']) - now() <= RENEW_BEFORE
    ):
        package = sign(ipa, config)
        if package_info(package)[0] != manifest['build_version']:
            raise ValueError('Unexpected signed build')
        verifier.compare_payload(package, ipa)
        meta = verifier.inspect_package(package, manifest, Path(config['apple_roots']))
        if datetime.fromisoformat(meta['expires_at']) <= expiry + timedelta(hours=12):
            raise ValueError('Signing did not extend the installed expiry by at least 12 hours')
        candidate = {'meta': meta, 'sha256': digest(package)}
        state['candidate'] = candidate
        state.pop('signing_retry', None)
        atomic_json(STATE, state)
    check_calendar(client)
    installed = phone(config)
    if not same_install(state['installed'], installed):
        raise ValueError('The installed release changed during signing')
    override = background_guard(installed, expiry)
    state['pending'] = {'previous': installed, 'started_at': now().isoformat()}
    atomic_json(STATE, state)
    receipt = phone(config, upgrade=(str(package), installed['build_version'], installed['bundle_path'],
                                     *(['ignore-receipt'] if override else [])))
    after = phone(config)
    if (after['build_version'] != installed['build_version'] or after['bundle_path'] == installed['bundle_path']
            or after['preferences_sha256'] != installed['preferences_sha256']
            or receipt is not None and not same_install(receipt, after)):
        raise ValueError('Updated build or saved preferences are unconfirmed')
    state.update(candidate['meta'], installed=after, last_install_at=now().isoformat())
    del state['pending'], state['candidate']
    state.pop('alerted_at', None)
    atomic_json(WORK/'last-install.json', {'before': installed, 'after': after, **candidate})
    return 'installed_verified'


def alert(state, status, config):
    """Tell the owner before the app stops opening, at most once a day."""
    urgent = datetime.fromisoformat(state['expires_at']) - now() <= ALERT_BEFORE
    stopped = status in ('signing_blocked', 'needs_attention')
    if status in ('not_due', 'installed_verified') or not (stopped or urgent) or quiet_hours(now()):
        return
    if state.get('signing_blocked', '').startswith('Home Assistant returned HTTP'):
        return  # Repeating a refused Home Assistant login could ban the server.
    if state.get('alerted_at') and now() - datetime.fromisoformat(state['alerted_at']) < timedelta(hours=24):
        return
    action = ('The automatic renewal stopped and needs a repair. Ask Claude to fix Arrmada signing.' if stopped
              else 'Keep the iPhone unlocked on home Wi-Fi for a while; the server retries every hour.')
    try:
        client = HAClient(Path(config['calendar_token_file']).read_text().strip())
        calendar_guard(client)  # No alerts on Shabbat or Yom Tov.
        client._request('POST', '/api/services/notify/' + config.get('notify_service', 'mobile_app_shuas_iphone_app'), {
            'message': 'Arrmada signing expires ' + state['expires_at'][:16].replace('T', ' ') + ' UTC. ' + action,
            'data': {'tag': 'arrmada-signing-renewal'}})
    except ProbeError as error:
        print('Alert not sent')
        if not re.search(r'HTTP (?:401|403|429)', str(error)):
            return
    except OSError:
        print('Alert not sent')
        return
    state['alerted_at'] = now().isoformat()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--stage', nargs=2, type=Path, metavar=('IPA', 'MAC_INVENTORY'))
    group.add_argument('--check', action='store_true', help='Read-only device readiness check')
    args = parser.parse_args()
    os.umask(0o077)
    WORK.mkdir(mode=0o700, exist_ok=True)
    config = configuration()
    with (WORK/'renewal.lock').open('a') as local, Path(config['shared_lock']).open('a') as shared:
        try:
            fcntl.flock(local, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(shared, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('Another signing job is running')
            return
        state = json.loads(STATE.read_text()) if STATE.exists() else {}
        if args.stage:
            stage(*args.stage, state, config)
            print('Reviewed Arrmada release staged')
            return
        if not state:
            raise ValueError('Stage an installed Arrmada release first')
        try:
            status = renew(state, config, args.check)
        except (Deferred, ProbeError) as error:
            status = 'deferred'
            if isinstance(error, SigningRetry):
                schedule_retry(state)
            print('Renewal deferred:', error if isinstance(error, Deferred) else 'Household calendar unavailable')
        except SigningFailed as error:
            status = 'signing_blocked'
            state['signing_blocked'] = str(error)
            print(error)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
            status = 'needs_attention'
            print(error if type(error) is ValueError else type(error).__name__)
        if not args.check:
            state.update(last_result=status, last_check_at=now().isoformat())
            atomic_json(STATE, state)
            alert(state, status, config)
            atomic_json(STATE, state)
        print(status)
        if status in ('signing_blocked', 'needs_attention') or args.check and status != 'ready':
            raise SystemExit(1)


if __name__ == '__main__':
    main()
