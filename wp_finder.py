#!/usr/bin/env python3
"""
wp_finder.py Bulk WordPress site discovery tool.

Probes domains via HTTP headers, known WP paths, and page content
to determine whether a target is running WordPress.

Examples:
    python wp_finder.py --input targets.txt --output wp_live.txt --threads 40
    python wp_finder.py example.com wordpress.org
    python wp_finder.py --generate candidates.txt --count 5000 --country pk --scan
"""

import argparse
import concurrent.futures
import re
import sys
from pathlib import Path
from queue import Queue
from threading import Lock, Thread
from urllib.parse import urljoin

import requests
import warnings

if sys.platform == 'win32':
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

warnings.filterwarnings('ignore', category=requests.packages.urllib3.exceptions.InsecureRequestWarning)

_WP_BODY = re.compile(
    r'wp-content|wp-includes|wordpress|wp-json'
    r'|/wp-login\.php|/wp-admin|xmlrpc\.php'
    r'|readme\.html|wp-comments-post\.php',
    re.I,
)

_PARKED = re.compile(
    r'domain\s+(is\s+)?parked'
    r'|domain.*for\s+sale'
    r'|buy\s+this\s+domain'
    r'|this\s+domain\s+is\s+expired'
    r'|domain\s+parking'
    r'|no\s+such\s+host'
    r'|dns.*(error|failure)',
    re.I,
)

_WP_HEADER = re.compile(r'wordpress|wp-', re.I)

WP_PATHS = [
    '/wp-login.php',
    '/xmlrpc.php',
    '/wp-json/',
    '/readme.html',
    '/wp-admin/',
]


GLOBAL_TLDS = [
    'com', 'net', 'org', 'info', 'biz',
    'online', 'site', 'tech', 'store', 'app', 'io', 'co',
]

COUNTRY_TLDS = {
    'pk': ['pk', 'com.pk', 'org.pk', 'net.pk'],
    'in': ['in', 'co.in', 'org.in', 'net.in'],
    'us': ['com', 'net', 'org', 'us'],
    'uk': ['co.uk', 'org.uk', 'me.uk'],
    'au': ['com.au', 'net.au', 'org.au'],
    'ca': ['ca', 'com', 'net'],
    'de': ['de', 'com', 'net', 'org'],
    'fr': ['fr', 'com', 'net', 'org'],
    'nl': ['nl', 'com', 'net', 'org'],
    'za': ['co.za', 'org.za', 'net.za'],
    'sa': ['com.sa', 'net.sa', 'org.sa'],
    'ae': ['ae', 'com', 'net'],
    'bd': ['com.bd', 'net.bd', 'org.bd'],
    'ng': ['com.ng', 'org.ng', 'net.ng'],
    'eg': ['com.eg', 'org.eg', 'net.eg'],
    'tr': ['com.tr', 'org.tr', 'net.tr'],
    'br': ['com.br', 'net.br', 'org.br'],
    'mx': ['com.mx', 'net.mx', 'org.mx'],
    'jp': ['jp', 'co.jp', 'or.jp'],
    'kr': ['kr', 'co.kr', 'or.kr'],
    'id': ['co.id', 'web.id', 'or.id'],
    'my': ['com.my', 'net.my', 'org.my'],
}

_SEED_WORDS = [
    'site', 'blog', 'web', 'tech', 'news', 'shop', 'media', 'host',
    'digital', 'code', 'smart', 'pro', 'guru', 'daily', 'world',
    'cloud', 'live', 'market', 'hub', 'zone', 'social', 'connect',
    'data', 'cyber', 'next', 'mega', 'fast', 'review', 'guide',
    'travel', 'health', 'food', 'fashion', 'auto', 'finance', 'edu',
    'sport', 'home', 'build', 'app', 'game', 'movie', 'music',
    'design', 'dev', 'seo', 'local', 'city', 'global', 'green',
    'secure', 'mobile', 'startup', 'office', 'store', 'career',
    'beauty', 'style', 'event', 'legal', 'fitness', 'crypto',
    'express', 'prime', 'vip', 'power', 'alpha', 'nova', 'spark',
    'pulse', 'orbit', 'pixel', 'shift', 'vision', 'atlas', 'apex',
]

NICHE_WORDS = {
    'tech':    ['dev', 'code', 'cloud', 'cyber', 'data', 'secure', 'digital', 'ai', 'robot', 'mobile'],
    'food':    ['food', 'recipe', 'taste', 'kitchen', 'dining', 'chef', 'cafe', 'bistro', 'fresh', 'spice'],
    'travel':  ['travel', 'trip', 'tour', 'journey', 'hotel', 'flight', 'guide', 'escape', 'adventure', 'vacation'],
    'finance': ['finance', 'money', 'invest', 'bank', 'loan', 'crypto', 'trade', 'market', 'wealth', 'budget'],
    'health':  ['health', 'fitness', 'wellness', 'care', 'clinic', 'doctor', 'nutrition', 'medical', 'therapy', 'yoga'],
    'fashion': ['style', 'fashion', 'trend', 'beauty', 'outfit', 'model', 'luxury', 'boutique', 'design', 'glam'],
    'blog':    ['blog', 'diary', 'notes', 'post', 'voice', 'daily', 'journal', 'insight', 'stories', 'musing'],
}


_TIMEOUT = 10.0
_MAX_TIMEOUT = 20.0
_PROGRESS_EXT = '.progress'

_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/125.0.0.0 Safari/537.36'
)
_HDRS = {'User-Agent': _UA}

DEVELOPER = 'V3n0mSh3ll'
GITHUB    = 'https://github.com/V3n0mSh3ll'
TAGLINE   = 'Born to hunt, built to find 🐍🔥'

_G = '\033[92m'   
_R = '\033[91m'  
_C = '\033[96m'  
_M = '\033[95m'   
_Y = '\033[93m'  
_0 = '\033[0m'

_lock = Lock()
_stats = {'checked': 0, 'found': 0, 'failed': 0}

def _req(url, timeout, method='head', proxies=None, verify=True):
    """Fire a single request with one retry at a longer timeout."""
    fn = requests.get if method == 'get' else requests.head
    try:
        return fn(url, headers=_HDRS, timeout=timeout,
                  allow_redirects=True, verify=verify, proxies=proxies), timeout
    except (requests.ConnectTimeout, requests.ReadTimeout):
        bump = min(timeout * 1.5, _MAX_TIMEOUT)
        if bump <= timeout:
            return None, timeout
        try:
            return fn(url, headers=_HDRS, timeout=bump,
                      allow_redirects=True, verify=verify, proxies=proxies), bump
        except requests.RequestException:
            return None, bump
    except requests.RequestException:
        return None, timeout


def _wp_in_headers(resp):
    """Check response headers for WordPress fingerprints."""
    if resp is None:
        return False
    hdrs = {k.lower(): v for k, v in resp.headers.items()}

    if 'x-pingback' in hdrs and 'xmlrpc.php' in hdrs['x-pingback']:
        return True
    if 'x-powered-by' in hdrs and _WP_HEADER.search(hdrs['x-powered-by']):
        return True
    if _WP_HEADER.search(hdrs.get('server', '')):
        return True
    if _WP_HEADER.search(hdrs.get('set-cookie', '')):
        return True
    return False


def _wp_in_body(resp):
    """Check page body for WordPress signatures (skip parked pages)."""
    if resp is None:
        return False
    try:
        body = resp.text
    except Exception:
        return False
    if _PARKED.search(body):
        return False
    return bool(_WP_BODY.search(body))


def _is_wp(resp):
    if resp is None:
        return False
    if resp.status_code not in (200, 301, 302, 403, 405):
        return False
    return _wp_in_headers(resp) or _wp_in_body(resp)


def _build_urls(target):
    """Expand a bare hostname into candidate URLs."""
    if target.startswith(('http://', 'https://')):
        return [target]

    host = target.strip('/ ')
    if not host:
        return []
    return sorted({
        f'https://{host}',
        f'http://{host}',
        f'https://www.{host}',
        f'http://www.{host}',
    })


def _probe_paths(base, timeout, proxies, verify):
    """Hit known WP paths and see if any confirm WordPress."""
    for p in WP_PATHS:
        resp, _ = _req(urljoin(base, p), timeout, method='get',
                       proxies=proxies, verify=verify)
        if resp and resp.status_code in (200, 301, 302, 403, 405) and _is_wp(resp):
            return urljoin(base, p)
    return None


def check_wp(target, timeout, proxies=None, verify=True):
    """
    Return the confirmed WP URL for *target*, or None.

    Tries HTTPS/HTTP variants, checks headers first (cheap HEAD),
    falls back to a full GET + known-path probing.
    """
    for url in _build_urls(target):
        resp, t = _req(url, timeout, proxies=proxies, verify=verify)
        if not resp:
            continue

        if resp.status_code in (200, 301, 302, 403, 405):
            if _wp_in_headers(resp):
                return url
            if resp.status_code in (200, 301, 302):
                full, _ = _req(url, t, method='get', proxies=proxies, verify=verify)
                if full and _is_wp(full):
                    return url

        hit = _probe_paths(url, timeout, proxies, verify)
        if hit:
            return hit

    if target.startswith('https://'):
        fallback = 'http://' + target[8:]
        resp, t = _req(fallback, timeout, proxies=proxies, verify=verify)
        if resp and resp.status_code in (200, 301, 302, 403, 405):
            if _wp_in_headers(resp):
                return fallback
            if resp.status_code in (200, 301, 302):
                full, _ = _req(fallback, t, method='get', proxies=proxies, verify=verify)
                if full and _is_wp(full):
                    return fallback
            hit = _probe_paths(fallback, timeout, proxies, verify)
            if hit:
                return hit

    return None


def _normalize(line):
    line = line.strip()
    if not line or line.startswith('#'):
        return None
    return line


def load_targets(filepath, extra):
    """Merge CLI targets + file targets, deduplicated, order preserved."""
    raw = list(extra or [])
    if filepath:
        p = Path(filepath)
        if not p.exists():
            raise FileNotFoundError(f'target file not found: {filepath}')
        with p.open('r', encoding='utf-8', errors='ignore') as fh:
            for ln in fh:
                t = _normalize(ln)
                if t:
                    raw.append(t)

    seen, out = set(), []
    for t in raw:
        t = t.strip()
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def load_words(path):
    if not path:
        return list(_SEED_WORDS)
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f'wordlist not found: {path}')
    words = []
    with p.open('r', encoding='utf-8', errors='ignore') as fh:
        for ln in fh:
            w = re.sub(r'[^a-z0-9-]', '', ln.strip().lower())
            if w:
                words.append(w)
    return words or list(_SEED_WORDS)


def generate_targets(outfile, count, tlds, words):
    """Build domain candidates by combining words × TLDs."""
    tlds = [t.strip().lstrip('.') for t in tlds if t.strip()] or ['com']
    seen, result = set(), []

    for w in words:
        for tld in tlds:
            d = f'{w}.{tld}'
            if d not in seen:
                seen.add(d)
                result.append(d)
            if len(result) >= count:
                break
        if len(result) >= count:
            break

    suffix = 1
    while len(result) < count:
        for w in words:
            for tld in tlds:
                d = f'{w}{suffix}.{tld}'
                if d not in seen:
                    seen.add(d)
                    result.append(d)
                if len(result) >= count:
                    break
            if len(result) >= count:
                break
        suffix += 1

    Path(outfile).write_text('\n'.join(result) + '\n', encoding='utf-8')
    return len(result)


def _load_progress(path):
    if not path.exists():
        return set()
    with path.open('r', encoding='utf-8', errors='ignore') as fh:
        return {ln.strip() for ln in fh if ln.strip()}


def _writer_thread(q, out_path, prog_path):
    """Drain the result queue and write to disk. Stops on sentinel None."""
    with open(out_path, 'a', encoding='utf-8') as out_fh, \
         open(prog_path, 'a', encoding='utf-8') as prog_fh:
        while True:
            item = q.get()
            if item is None:
                break
            target, wp_url = item
            if wp_url:
                out_fh.write(wp_url + '\n')
                out_fh.flush()
            prog_fh.write(target + '\n')
            prog_fh.flush()
            q.task_done()


def _can_unicode():
    """Quick check - can stdout actually render box-drawing chars?"""
    try:
        '╔═╗║╚╝─'.encode(sys.stdout.encoding or 'ascii')
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def banner():
    w = 62
    use_box = _can_unicode()

    def vlen(txt):
        n = 0
        for ch in txt:
            n += 2 if ord(ch) > 0xFFFF or 0x1F300 <= ord(ch) <= 0x1FAFF else 1
        return n

    def pad(colored, plain):
        return colored + ' ' * (w - vlen(plain))

    t1 = f' WP Site Finder  |  {DEVELOPER} '
    c1 = f' {_M}WP Site Finder{_C}  |  {_G}{DEVELOPER}{_C} '
    t2 = f' GitHub: {GITHUB} '
    c2 = f' {_Y}GitHub:{_0} {_G}{GITHUB}{_C} '
    safe_tag = TAGLINE if use_box else re.sub(r'[^\x00-\x7F]', '', TAGLINE).strip()
    t3 = f' {safe_tag} '
    c3 = f' {_Y}{safe_tag}{_0}{_C} '

    if use_box:
        tl, h, tr = '\u2554', '\u2550', '\u2557'
        vl, hr, bl, br = '\u2551', '\u2500', '\u255a', '\u255d'
        top = tl + h * w + tr
        mid = vl + hr * w + vl
        bot = bl + h * w + br
        print(
            f'{_C}{top}\n'
            f'{vl}{pad(c1, t1)}{vl}\n'
            f'{mid}\n'
            f'{vl}{pad(c2, t2)}{vl}\n'
            f'{vl}{pad(c3, t3)}{vl}\n'
            f'{bot}{_0}\n'
        )
    else:
        edge = '+' + '=' * w + '+'
        sep  = '+' + '-' * w + '+'
        print(
            f'{_C}{edge}\n'
            f'|{pad(c1, t1)}|\n'
            f'{sep}\n'
            f'|{pad(c2, t2)}|\n'
            f'|{pad(c3, t3)}|\n'
            f'{edge}{_0}\n'
        )


def main():
    ap = argparse.ArgumentParser(
        description='Bulk WordPress discovery tool. Probes domains for WP fingerprints.',
    )
    ap.add_argument('targets', nargs='*', help='domains or URLs to scan')
    ap.add_argument('-i', '--input',   help='file with one target per line')
    ap.add_argument('-o', '--output',  default='wp_live.txt', help='save confirmed WP sites here')
    ap.add_argument('-t', '--threads', type=int, default=20, help='concurrent workers (default 20)')
    ap.add_argument('--timeout',  type=float, default=_TIMEOUT, help='HTTP timeout in seconds')
    ap.add_argument('--proxy',    help='HTTP/HTTPS proxy (e.g. http://127.0.0.1:8080)')
    ap.add_argument('--no-verify', action='store_true', help='skip SSL certificate verification')
    ap.add_argument('--resume',   action='store_true', help='skip previously scanned targets')

    gen = ap.add_argument_group('target generation')
    gen.add_argument('--generate', metavar='FILE', help='generate a candidate domain list')
    gen.add_argument('--scan',     action='store_true', help='scan generated list immediately')
    gen.add_argument('--count',    type=int, default=2000, help='number of candidates to generate')
    gen.add_argument('--tlds',     default=','.join(GLOBAL_TLDS), help='comma-separated TLDs')
    gen.add_argument('--country',  help='country code for TLD selection (e.g. pk, in, us)')
    gen.add_argument('--worldwide', action='store_true', help='use global TLD list')
    gen.add_argument('--niche',    choices=list(NICHE_WORDS), help='niche-specific seed words')
    gen.add_argument('--words',    metavar='FILE', help='custom word list file')
    args = ap.parse_args()

    if args.generate:
        words = NICHE_WORDS.get(args.niche) if args.niche else load_words(args.words)
        tlds  = GLOBAL_TLDS if args.worldwide else args.tlds.split(',')

        if args.country:
            cc = args.country.strip().lower()
            if cc in COUNTRY_TLDS:
                tlds = COUNTRY_TLDS[cc]
            else:
                print(f'[!] Unknown country code "{args.country}", falling back to --tlds.')

        n = generate_targets(args.generate, args.count, tlds, words)
        print(f'\n[+] Generated {n} candidate domains -> {args.generate}')
        if args.niche:
            print(f'   Niche: {args.niche}')
        if args.country and args.country.strip().lower() in COUNTRY_TLDS:
            print(f'   TLDs : {", ".join(tlds)}')

        if not args.scan:
            print(f'\nTo scan them:\n  python wp_finder.py -i {args.generate} -o wp_live.txt -t 40')
            sys.exit(0)
        args.input = args.generate

    targets = load_targets(args.input, args.targets)
    if not targets:
        print('No targets. Pass domains on the CLI or use --input / --generate.')
        sys.exit(1)

    out_path  = Path(args.output)
    prog_path = out_path.with_name(out_path.name + _PROGRESS_EXT)
    proxies   = {'http': args.proxy, 'https': args.proxy} if args.proxy else None
    verify    = not args.no_verify

    done = set()
    if args.resume and prog_path.exists():
        done = _load_progress(prog_path)
        print(f'Resuming -- {len(done)} targets already scanned, skipping.')

    if not args.resume:
        out_path.write_text('', encoding='utf-8')
        prog_path.write_text('', encoding='utf-8')

    pending = [t for t in targets if t not in done]
    total   = len(pending)
    if total == 0:
        print('Nothing left to scan. Remove --resume or use a different list.')
        sys.exit(0)

    print(f'\n[*] Starting WordPress scan')
    print(f'   Targets : {total}')
    print(f'   Threads : {args.threads}')
    print(f'   Timeout : {args.timeout}s')
    print(f'   Output  : {out_path}\n')

    wq = Queue()
    writer = Thread(target=_writer_thread, args=(wq, out_path, prog_path), daemon=True)
    writer.start()

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.threads) as pool:
        jobs = {
            pool.submit(check_wp, t, args.timeout, proxies=proxies, verify=verify): t
            for t in pending
        }
        for fut in concurrent.futures.as_completed(jobs):
            target = jobs[fut]
            try:
                result = fut.result()
            except Exception as exc:
                with _lock:
                    _stats['checked'] += 1
                    _stats['failed'] += 1
                    idx = _stats['checked']
                print(f'[!] {idx}/{total} error: {target} -- {exc}')
                wq.put((target, None))
                continue

            with _lock:
                _stats['checked'] += 1
                if result:
                    _stats['found'] += 1
                    idx = _stats['checked']
                    print(f'{_G}[+] {idx}/{total} WP found: {result}{_0}')
                else:
                    _stats['failed'] += 1
                    idx = _stats['checked']
                    print(f'{_R}[-] {idx}/{total} not WP: {target}{_0}')

            wq.put((target, result))

    wq.put(None)
    writer.join()

    print(f'\n[+] Scan complete')
    print(f'   Checked : {_stats["checked"]}')
    print(f'   Found   : {_stats["found"]}')
    print(f'   Missed  : {_stats["failed"]}')
    print(f'   Results : {out_path}')


if __name__ == '__main__':
    banner()
    main()
