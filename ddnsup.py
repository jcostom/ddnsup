#!/usr/bin/env python3
"""ddnsup - Dynamic DNS updater for Cloudflare, DNS Made Easy and DNS-O-Matic."""

import hashlib
import hmac
import ipaddress
import logging
import os
import sys
import time
from types import SimpleNamespace

import requests

VER = '2.0.1'
USER_AGENT = f'ddnsup.py/{VER}'
IPCACHE = '/config/ip.cache.txt'
HEARTBEAT = '/tmp/ddnsup.heartbeat'
HTTP_DATE_STRING = '%a, %d %b %Y %H:%M:%S GMT'
HTTP_TIMEOUT = (5, 20)  # (connect, read) seconds, applied to every request
MAX_RETRY_DELAY = 3600  # cap for the backoff after a failed update

logger = logging.getLogger('ddnsup')

# Strings that must never appear in log output (API keys, tokens, ...).
# Filled in by load_config() and applied by redact().
SECRETS: list[str] = []


class ProviderError(Exception):
    """A DNS provider rejected a request or returned something unexpected."""


class ConfigError(Exception):
    """The container was started with missing or invalid settings."""


# --- Configuration ---

def env(name: str, legacy: str | None = None, default=None):
    """Read an env var, falling back to its pre-1.0 name, then to default.

    Empty values count as unset, so `- CF_TTL=` in a compose file still
    falls back. Using a legacy name logs a deprecation warning.
    """
    value = os.getenv(name)
    if value:
        return value
    if legacy:
        value = os.getenv(legacy)
        if value:
            logger.warning(f'{legacy} is deprecated and will be removed in a '
                           f'future release; please rename it to {name}.')
            return value
    return default


def env_flag(name: str, legacy: str | None = None,
             default: bool = False) -> bool:
    value = env(name, legacy)
    if value is None:
        return default
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


def env_int(name: str, legacy: str | None = None,
            default: int | None = None) -> int | None:
    value = env(name, legacy)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        raise ConfigError(f'{name} must be a whole number, got {value!r}')


def require(**values) -> None:
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise ConfigError(f'missing required variable(s): {", ".join(missing)}')


def load_config() -> SimpleNamespace:
    cfg = SimpleNamespace(
        ipaddr_src=env('IPADDR_SRC', default='https://ipv4.icanhazip.com/'),
        interval=env_int('INTERVAL', default=300),
        provider=env('PROVIDER'),
        sitename=env('SITENAME', default='mysite'),
        notify_on_start=env_flag('NOTIFY_ON_START'),
    )

    records = env('RECORDS')
    match cfg.provider:
        case 'cf':
            cfg.cf_apitoken = env('CF_APITOKEN', 'APITOKEN')
            cfg.cf_zoneid = env('CF_ZONEID', 'CFZONEID')
            cfg.cf_ttl = env_int('CF_TTL', 'TTL', default=1)
            cfg.cf_proxied = env_flag('CF_PROXIED', 'PROXIED', default=False)
            require(CF_APITOKEN=cfg.cf_apitoken, CF_ZONEID=cfg.cf_zoneid,
                    RECORDS=records)
            SECRETS.append(cfg.cf_apitoken)
        case 'dme':
            cfg.dme_apikey = env('DME_APIKEY', 'APIKEY')
            cfg.dme_secretkey = env('DME_SECRETKEY', 'SECRETKEY')
            cfg.dme_zoneid = env('DME_ZONEID', 'DMEZONEID')
            cfg.dme_ttl = env_int('DME_TTL', 'TTL', default=1800)
            require(DME_APIKEY=cfg.dme_apikey,
                    DME_SECRETKEY=cfg.dme_secretkey,
                    DME_ZONEID=cfg.dme_zoneid, RECORDS=records)
            SECRETS.extend([cfg.dme_apikey, cfg.dme_secretkey])
        case 'dnsomatic':
            cfg.dom_user = env('DOM_USER', 'DOMUSER')
            cfg.dom_passwd = env('DOM_PASSWD', 'DOMPASSWD')
            cfg.dom_wildcard = env('DOM_WILDCARD', 'WILDCARD', 'NOCHG')
            cfg.dom_mx = env('DOM_MX', 'MX', 'NOCHG')
            cfg.dom_backupmx = env('DOM_BACKUPMX', 'BACKUPMX', 'NOCHG')
            # all.dnsomatic.com updates every service on the account.
            records = records or 'all.dnsomatic.com'
            require(DOM_USER=cfg.dom_user, DOM_PASSWD=cfg.dom_passwd)
            SECRETS.append(cfg.dom_passwd)
        case _:
            raise ConfigError(f'PROVIDER must be one of cf, dme, dnsomatic; '
                              f'got {cfg.provider!r}')

    cfg.records = [r.strip() for r in records.split(',') if r.strip()]
    if not cfg.records:
        raise ConfigError('RECORDS does not contain any record names')

    # Notifications
    cfg.use_telegram = env_flag('USE_TELEGRAM', 'USETELEGRAM')
    cfg.telegram_chatid = env('TELEGRAM_CHATID', 'CHATID')
    cfg.telegram_token = env('TELEGRAM_TOKEN', 'MYTOKEN')
    if cfg.use_telegram:
        require(TELEGRAM_CHATID=cfg.telegram_chatid,
                TELEGRAM_TOKEN=cfg.telegram_token)
        SECRETS.append(cfg.telegram_token)

    cfg.use_pushover = env_flag('USE_PUSHOVER', 'USEPUSHOVER')
    cfg.pushover_app_token = env('PUSHOVER_APP_TOKEN')
    cfg.pushover_user_key = env('PUSHOVER_USER_KEY')
    if cfg.use_pushover:
        require(PUSHOVER_APP_TOKEN=cfg.pushover_app_token,
                PUSHOVER_USER_KEY=cfg.pushover_user_key)
        SECRETS.extend([cfg.pushover_app_token, cfg.pushover_user_key])

    cfg.use_pushbullet = env_flag('USE_PUSHBULLET', 'USEPUSHBULLET')
    cfg.pushbullet_apikey = env('PUSHBULLET_APIKEY')
    if cfg.use_pushbullet:
        require(PUSHBULLET_APIKEY=cfg.pushbullet_apikey)
        SECRETS.append(cfg.pushbullet_apikey)

    # Alexa "Notify Me" - add this Skill to your Alexa account first.
    cfg.use_alexa = env_flag('USE_ALEXA', 'USEALEXA')
    cfg.alexa_accesscode = env('ALEXA_ACCESSCODE')
    if cfg.use_alexa:
        require(ALEXA_ACCESSCODE=cfg.alexa_accesscode)
        SECRETS.append(cfg.alexa_accesscode)

    return cfg


def redact(text: str) -> str:
    for secret in SECRETS:
        if secret:
            text = text.replace(secret, '***')
    return text


# --- HTTP ---

class HttpSession(requests.Session):
    """A requests Session that never waits forever."""

    def __init__(self):
        super().__init__()
        self.headers['User-Agent'] = USER_AGENT

    def request(self, *args, **kwargs):
        kwargs.setdefault('timeout', HTTP_TIMEOUT)
        return super().request(*args, **kwargs)


def check_response(r: requests.Response, what: str) -> None:
    if not r.ok:
        raise ProviderError(f'{what} failed: HTTP {r.status_code} '
                            f'{r.text.strip()[:300]}')


def get_current_ip(http: requests.Session, url: str) -> str:
    r = http.get(url)
    r.raise_for_status()
    text = r.text.strip()
    try:
        return str(ipaddress.IPv4Address(text))
    except ValueError:
        raise ProviderError(f'{url} did not return an IPv4 address: '
                            f'{text[:80]!r}')


# --- DNS providers ---
#
# Each provider has:
#   records        list of record names from RECORDS
#   can_reconcile  True if update() reads the record's current value first and
#                  skips records that already point at the IP. Those
#                  providers are updated at every startup, so DNS that drifted
#                  away from the cache gets repaired.
#   update(ip, records) -> (changed, current, failed)
#                  Never raises. changed and current hold display names
#                  (FQDNs where known) of records that were updated or
#                  already correct; failed holds the RECORDS entries that
#                  must be retried.

class Cloudflare:
    API = 'https://api.cloudflare.com/client/v4'
    can_reconcile = True

    def __init__(self, http, cfg):
        self.http = http
        self.zone_id = cfg.cf_zoneid
        self.ttl = cfg.cf_ttl
        self.proxied = cfg.cf_proxied
        self.records = cfg.records
        self.headers = {'Authorization': f'Bearer {cfg.cf_apitoken}'}
        self.domain = None

    def _get(self, path: str, **params):
        r = self.http.get(f'{self.API}{path}', headers=self.headers,
                          params=params)
        check_response(r, f'Cloudflare GET {path}')
        body = r.json()
        if not body.get('success'):
            raise ProviderError(f'Cloudflare GET {path} failed: '
                                f'{body.get("errors")}')
        return body['result']

    def fqdn(self, record: str) -> str:
        # Bug #24: RECORDS may name the zone apex itself.
        if record == self.domain or record.endswith(f'.{self.domain}'):
            return record
        return f'{record}.{self.domain}'

    def update(self, ip: str, records: list[str]) -> tuple[list, list, list]:
        changed, current, failed = [], [], []
        try:
            if self.domain is None:
                self.domain = self._get(f'/zones/{self.zone_id}')['name']
        except (requests.RequestException, ProviderError,
                ValueError, KeyError) as e:
            logger.error(f'Could not look up Cloudflare zone: {redact(str(e))}')
            return [], [], list(records)

        for record in records:
            name = self.fqdn(record)
            try:
                # Ask for A records only. Without the type filter the apex
                # lookup can return the zone's TXT or MX record instead.
                found = self._get(f'/zones/{self.zone_id}/dns_records',
                                  type='A', name=name)
                found = [x for x in found
                         if x['type'] == 'A' and x['name'].lower() == name.lower()]
                if len(found) != 1:
                    raise ProviderError(f'expected exactly one A record '
                                        f'named {name}, found {len(found)}')
                if found[0]['content'] == ip:
                    logger.info(f'{name} already points at {ip}, skipping.')
                    current.append(name)
                    continue
                url = f'{self.API}/zones/{self.zone_id}/dns_records/{found[0]["id"]}'
                r = self.http.patch(url, headers=self.headers, json={
                    'content': ip, 'ttl': self.ttl, 'proxied': self.proxied})
                check_response(r, f'Cloudflare update of {name}')
                if not r.json().get('success'):
                    raise ProviderError(f'Cloudflare update of {name} failed: '
                                        f'{r.json().get("errors")}')
                logger.info(f'Updated {name} to {ip}')
                changed.append(name)
            except (requests.RequestException, ProviderError,
                    ValueError, KeyError) as e:
                logger.error(f'Failed to update {name}: {redact(str(e))}')
                failed.append(record)
        return changed, current, failed


class DnsMadeEasy:
    API = 'https://api.dnsmadeeasy.com/V2.0/dns/managed'
    can_reconcile = True

    def __init__(self, http, cfg):
        self.http = http
        self.zone_id = cfg.dme_zoneid
        self.api_key = cfg.dme_apikey
        self.secret_key = cfg.dme_secretkey
        self.ttl = cfg.dme_ttl
        self.records = cfg.records
        self.domain = None

    def _headers(self) -> dict:
        now = time.strftime(HTTP_DATE_STRING, time.gmtime())
        digest = hmac.new(self.secret_key.encode(), now.encode(),
                          hashlib.sha1).hexdigest()
        return {
            'X-dnsme-apiKey': self.api_key,
            'X-dnsme-hmac': digest,
            'X-dnsme-requestDate': now,
        }

    def _get(self, path: str, **params):
        r = self.http.get(f'{self.API}{path}', headers=self._headers(),
                          params=params)
        check_response(r, f'DNS Made Easy GET {path}')
        return r.json()

    def fqdn(self, record: str) -> str:
        return f'{record}.{self.domain}' if record else self.domain

    def update(self, ip: str, records: list[str]) -> tuple[list, list, list]:
        changed, current, failed = [], [], []
        try:
            if self.domain is None:
                self.domain = self._get(f'/{self.zone_id}')['name']
        except (requests.RequestException, ProviderError,
                ValueError, KeyError) as e:
            logger.error(f'Could not look up DNS Made Easy zone: {redact(str(e))}')
            return [], [], list(records)

        for record in records:
            name = self.fqdn(record)
            try:
                # Ask for A records only; the name filter alone can also
                # return TXT/MX records with the same name.
                found = self._get(f'/{self.zone_id}/records',
                                  recordName=record, type='A')['data']
                found = [x for x in found
                         if x['type'] == 'A' and x['name'].lower() == record.lower()]
                if len(found) != 1:
                    raise ProviderError(f'expected exactly one A record '
                                        f'named {name}, found {len(found)}')
                if found[0]['value'] == ip:
                    logger.info(f'{name} already points at {ip}, skipping.')
                    current.append(name)
                    continue
                record_id = found[0]['id']
                r = self.http.put(
                    f'{self.API}/{self.zone_id}/records/{record_id}',
                    headers=self._headers(),
                    json={'name': record, 'type': 'A', 'value': ip,
                          'id': record_id, 'gtdLocation': 'DEFAULT',
                          'ttl': self.ttl})
                check_response(r, f'DNS Made Easy update of {name}')
                logger.info(f'Updated {name} to {ip}')
                changed.append(name)
            except (requests.RequestException, ProviderError,
                    ValueError, KeyError) as e:
                logger.error(f'Failed to update {name}: {redact(str(e))}')
                failed.append(record)
        return changed, current, failed


class DnsOMatic:
    URL = 'https://updates.dnsomatic.com/nic/update'
    # DNS-O-Matic can't be read back, so rely on the IP cache.
    can_reconcile = False

    def __init__(self, http, cfg):
        self.http = http
        self.auth = (cfg.dom_user, cfg.dom_passwd)
        self.wildcard = cfg.dom_wildcard
        self.mx = cfg.dom_mx
        self.backupmx = cfg.dom_backupmx
        self.records = cfg.records

    def update(self, ip: str, records: list[str]) -> tuple[list, list, list]:
        changed, current, failed = [], [], []
        for record in records:
            try:
                r = self.http.get(self.URL, auth=self.auth, params={
                    'hostname': record, 'myip': ip,
                    'wildcard': self.wildcard, 'mx': self.mx,
                    'backmx': self.backupmx})
                text = r.text.strip()
                logger.info(f'DNS-O-Matic response for {record}: {text}')
                # Success is "good <ip>" or "nochg <ip>"; anything else
                # (badauth, abuse, nohost, 911, ...) is a failure.
                status = text.split()[0] if text else ''
                if not r.ok or status not in ('good', 'nochg'):
                    raise ProviderError(f'HTTP {r.status_code}: {text[:200]}')
                (changed if status == 'good' else current).append(record)
            except (requests.RequestException, ProviderError) as e:
                logger.error(f'Failed to update {record}: {redact(str(e))}')
                failed.append(record)
        return changed, current, failed


PROVIDERS = {'cf': Cloudflare, 'dme': DnsMadeEasy, 'dnsomatic': DnsOMatic}


# --- Notifications ---

def send_telegram(http, cfg, msg: str) -> None:
    # Plain Bot API call. The token is part of the URL, so errors from this
    # function are passed through redact() before they are logged.
    url = f'https://api.telegram.org/bot{cfg.telegram_token}/sendMessage'
    http.post(url, data={'chat_id': cfg.telegram_chatid, 'text': msg}).raise_for_status()


def send_pushover(http, cfg, msg: str) -> None:
    http.post('https://api.pushover.net/1/messages.json', data={
        'token': cfg.pushover_app_token, 'user': cfg.pushover_user_key,
        'message': msg}).raise_for_status()


def send_pushbullet(http, cfg, msg: str) -> None:
    http.post('https://api.pushbullet.com/v2/pushes',
              headers={'Authorization': f'Bearer {cfg.pushbullet_apikey}'},
              json={'type': 'note', 'body': msg}).raise_for_status()


def send_alexa(http, cfg, msg: str) -> None:
    http.post('https://api.notifymyecho.com/v1/NotifyMe', json={
        'notification': msg,
        'accessCode': cfg.alexa_accesscode}).raise_for_status()


NOTIFIERS = [
    ('use_telegram', 'Telegram', send_telegram),
    ('use_pushover', 'Pushover', send_pushover),
    ('use_pushbullet', 'Pushbullet', send_pushbullet),
    ('use_alexa', 'Alexa', send_alexa),
]


def send_notifications(http, cfg, msg: str) -> None:
    for flag, label, send in NOTIFIERS:
        if not getattr(cfg, flag):
            continue
        try:
            send(http, cfg, msg)
            logger.info(f'{label} notification sent')
        except requests.RequestException as e:
            # A failed notification must never stop DNS updates.
            logger.error(f'{label} notification failed: {redact(str(e))}')


# --- State files ---

def read_cache() -> str | None:
    try:
        with open(IPCACHE) as f:
            return f.read().strip() or None
    except FileNotFoundError:
        return None
    except OSError as e:
        logger.warning(f'Could not read {IPCACHE}: {e}')
        return None


def write_cache(ip: str) -> None:
    try:
        with open(IPCACHE, 'w') as f:
            f.write(ip)
    except OSError as e:
        logger.warning(f'Could not write {IPCACHE}: {e}')


def touch_heartbeat() -> None:
    try:
        with open(HEARTBEAT, 'w') as f:
            f.write(str(time.time()))
    except OSError:
        pass


def healthcheck() -> int:
    """Exit status for Docker's HEALTHCHECK: 0 if the main loop is alive."""
    try:
        interval = int(os.getenv('INTERVAL') or 300)
        age = time.time() - os.path.getmtime(HEARTBEAT)
    except (OSError, ValueError):
        return 1
    return 0 if age < 2 * interval + 120 else 1


# --- Main loop ---

def startup_message(cfg, ip: str, changed: list, current: list,
                    failed: list, note: str = '') -> str:
    parts = []
    if changed:
        parts.append(f'updated {", ".join(changed)}')
    if current:
        parts.append(f'{", ".join(current)} already current')
    if failed:
        parts.append(f'FAILED {", ".join(failed)} (will retry)')
    if note:
        parts.append(note)
    return f'[{cfg.sitename}] ddnsup {VER} started. IP {ip}; {"; ".join(parts)}.'


def run(cfg, http, provider) -> None:
    cached_ip = read_cache()
    target_ip = None       # the IP the records should point at
    pending: set[str] = set()  # records still to be updated to target_ip
    retry_delay = cfg.interval
    next_attempt = 0.0
    # Report the result of the first check: always with NOTIFY_ON_START,
    # and whenever there was no cache file (a fresh install, or the cache
    # was removed on purpose to confirm a new version works).
    startup_notice = cfg.notify_on_start or cached_ip is None
    if startup_notice:
        reason = 'NOTIFY_ON_START is set' if cfg.notify_on_start else 'no IP cache found'
        logger.info(f'Will send a startup notification ({reason}).')

    while True:
        touch_heartbeat()
        try:
            ip = get_current_ip(http, cfg.ipaddr_src)
        except (requests.RequestException, ProviderError) as e:
            logger.warning(f'Could not determine current IP: {e}')
            ip = None

        if ip and ip != target_ip:
            if target_ip is None and not provider.can_reconcile \
                    and ip == cached_ip:
                logger.info(f'IP {ip} matches the cache, no action taken.')
                if startup_notice:
                    send_notifications(http, cfg, startup_message(
                        cfg, ip, [], [], [],
                        'matches the cache, no update sent'))
                    startup_notice = False
            elif target_ip is None:
                logger.info(f'Current IP is {ip}, checking records.')
                pending = set(provider.records)
            else:
                logger.info(f'IP changed from {target_ip} to {ip}')
                pending = set(provider.records)
            target_ip = ip
            retry_delay = cfg.interval
            next_attempt = 0.0
        elif ip and not pending:
            logger.info('No change in IP, no action taken.')

        if pending and time.monotonic() >= next_attempt:
            try:
                changed, current, failed = provider.update(
                    target_ip, [r for r in provider.records if r in pending])
            except Exception:  # a bug, not an API error; keep running
                logger.exception('Unexpected error during update')
                changed, current, failed = [], [], list(pending)
            if startup_notice:
                # One message covering the first check, in place of the
                # usual change notification.
                send_notifications(http, cfg, startup_message(
                    cfg, target_ip, changed, current, failed))
                startup_notice = False
            elif changed:
                now = time.strftime('%B %d, %Y at %H:%M')
                send_notifications(
                    http, cfg, f'[{cfg.sitename}] {", ".join(changed)} '
                               f'changed on {now}. New IP == {target_ip}.')
            pending = set(failed)
            if pending:
                logger.warning(f'{len(pending)} record(s) not updated; '
                               f'retrying in {retry_delay}s.')
                next_attempt = time.monotonic() + retry_delay
                retry_delay = min(retry_delay * 2, MAX_RETRY_DELAY)
            else:
                # Only now is it safe to remember the IP: a failed update
                # stays pending and is retried.
                write_cache(target_ip)
                cached_ip = target_ip
                retry_delay = cfg.interval

        time.sleep(cfg.interval)


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == '--healthcheck':
        return healthcheck()

    debug = env_flag('DEBUG')
    logging.basicConfig(level=logging.DEBUG if debug else logging.INFO,
                        format='[%(levelname)s] %(asctime)s %(message)s',
                        datefmt='[%d %b %Y %H:%M:%S %Z]')
    # urllib3 logs full request URLs at DEBUG, and the Telegram token is
    # part of the URL. Keep it quiet even when DEBUG=1.
    logging.getLogger('urllib3').setLevel(logging.WARNING)

    try:
        cfg = load_config()
    except ConfigError as e:
        logger.error(f'Configuration error: {e}. Exiting.')
        return 1

    logger.info(f'ddnsup {VER} starting: provider={cfg.provider}, '
                f'records={",".join(cfg.records)}, interval={cfg.interval}s')
    http = HttpSession()
    provider = PROVIDERS[cfg.provider](http, cfg)
    try:
        run(cfg, http, provider)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == '__main__':
    sys.exit(main())
