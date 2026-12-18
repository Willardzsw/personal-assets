"""配置 C 的可重复维护流程（替代以往每轮新写一次性脚本的方式）。

用法（在 TVBOX_repo 目录下）:
  python -X utf8 tools/c_update.py snapshot        # 备份当前 C 相关文件到 ../.c_runs/<日期>/
  python -X utf8 tools/c_update.py seed-legacy     # 一次性：导入 2026-11-21 的逐条预检作为上一轮记录
  python -X utf8 tools/c_update.py live-check      # 直播：预检 + 两轮 FFmpeg 解码，写入 health.json
  python -X utf8 tools/c_update.py vod-check       # 直接点播接口：分类/详情 + 样本两轮解码
  python -X utf8 tools/c_update.py upstream        # 上游清单变化报告（只报告，不自动合并）
  python -X utf8 tools/c_update.py build           # 按健康记录生成 C 自有直播清单，更新 profile-c.json
  python -X utf8 tools/c_update.py manifest        # 重新生成 assets/c/manifest.json
  python -X utf8 tools/c_update.py online-check    # 推送后核对线上文件与本地一致

规则（与 CLAUDE.md 一致）:
  - 超时、DNS、TLS、403、429、IPv6、非 HTTP 协议 记为 unverified，不判失效。
  - 只有 DEFINITE 里的明确失败，且最近两轮（相隔 >=7 天）都失败，才从 C 的生成清单中下线；
    下线条目记录在 assets/c/retired.json，下次检测恢复后自动回到清单。
  - 原始清单（vendor/、assets/c/*.m3u）不改；C 使用 assets/c/live/ 下的生成副本，A/B 不受影响。
  - health.json / retired.json 只保存主机名和条目哈希，不保存完整 URL（避免泄露带凭据地址）。
"""
import asyncio, collections, datetime, hashlib, ipaddress, json, os, pathlib, re, subprocess, sys, threading, time, urllib.parse, zipfile
import concurrent.futures

ROOT = pathlib.Path(__file__).resolve().parent.parent
TODAY = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=7))).date().isoformat()
WORK = ROOT.parent / '.c_runs' / TODAY.replace('-', '')
DEPS = pathlib.Path(os.environ.get('TVBOX_DEPS', ROOT.parent / '.audit_deps'))
OWN = 'https://raw.githubusercontent.com/Willardzsw/personal-assets/'
BRANCH = 'source/xiongjian83'
PROFILE = ROOT / 'profile-c.json'
HEALTH = ROOT / 'assets/c/health.json'
RETIRED = ROOT / 'assets/c/retired.json'
LIVE_OUT = ROOT / 'assets/c/live'
DEFINITE = {'http_400', 'http_404', 'http_410', 'not_media', 'empty_playlist', 'segment_http_404'}
MIN_GAP_DAYS = 7
HISTORY_KEEP = 6
BAD_DECODE = re.compile(r'Packet corrupt|corrupt input packet|PES packet size mismatch|error while decoding|Error submitting packet to decoder|Invalid data found|decode_slice_header error|Header missing|Invalid NAL unit size|moov atom not found|could not find codec parameters|HTTP error|Server returned [45]\d\d|Connection refused|Connection timed out|Input/output error|Failed to resolve hostname', re.I)


def jload(p, default=None):
    p = pathlib.Path(p)
    return json.loads(p.read_text('utf-8-sig')) if p.exists() else default


def jsave(p, v):
    p = pathlib.Path(p); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(v, ensure_ascii=False, indent=2) + '\n', encoding='utf8', newline='\n')


def deps():
    sys.path.insert(0, str(DEPS))
    import aiohttp, imageio_ffmpeg  # noqa
    return aiohttp, imageio_ffmpeg


def key_for(url, headers):
    # 与 2026-11-01 / 11-21 审计相同的键，便于延续历史
    return hashlib.sha256(json.dumps([url, headers], sort_keys=True).encode()).hexdigest()


def host_of(url):
    return urllib.parse.urlsplit(url).hostname or ''


# ---------------------------------------------------------------- 直播清单解析

def source_path(live):
    """C 的一个直播入口 -> 仓库里的原始清单路径（生成副本追溯到 _source）。"""
    if live.get('_source'):
        return live['_source']
    url = live['url']
    assert url.startswith(OWN), '非自有地址: ' + live.get('name', '')
    suffix = url[len(OWN):]
    if suffix.startswith('main/'):
        return suffix.split('/', 1)[1]
    assert suffix.startswith(BRANCH + '/'), suffix
    return suffix[len(BRANCH) + 1:]


def parse_list(rel, live):
    """返回 (lines, entries)。entries 记录所在行号，便于原样过滤。解析规则与历史审计一致。"""
    text = (ROOT / rel).read_text('utf-8-sig')
    lines = text.splitlines()
    m3u = text.lstrip().startswith('#EXTM3U')
    default = {'User-Agent': live.get('ua', 'Mozilla/5.0'), 'Accept': '*/*'}
    entries = []; name = ''; group = ''; overrides = {}; block = None
    for i, line0 in enumerate(lines):
        line = line0.strip()
        if not line:
            continue
        if line.startswith('#EXTINF:'):
            name = line.rsplit(',', 1)[-1]; overrides = {}; block = i
            m = re.search(r'group-title="([^"]*)"', line); group = m[1] if m else ''
            continue
        if line.startswith('#EXTVLCOPT:'):
            opt = line.split(':', 1)[1]
            for pre, h in [('http-user-agent=', 'User-Agent'), ('http-referrer=', 'Referer')]:
                if opt.startswith(pre):
                    overrides[h] = opt[len(pre):]
            continue
        if line.startswith('#'):
            continue
        if not m3u:
            if ',#genre#' in line:
                group = line.split(',', 1)[0]; continue
            if ',' not in line:
                continue
            name, line = line.split(',', 1); block = i
        if not name:
            continue
        for raw in re.split(r'#(?=(?:https?|rtmp|rtsp|udp)://)', line):
            url = raw.split('$', 1)[0].strip()
            headers = dict(default, **overrides)
            if '|' in url:
                url, q = url.split('|', 1); headers.update(dict(urllib.parse.parse_qsl(q)))
            entries.append({'list': rel, 'line': i, 'block': block if m3u else i, 'name': name, 'group': group,
                            'raw': raw, 'url': url, 'headers': headers, 'key': key_for(url, headers)})
    return lines, entries, m3u


def inventory():
    cfg = jload(PROFILE)
    out = []
    for live in cfg['lives']:
        rel = source_path(live)
        _, entries, _ = parse_list(rel, live)
        out.extend(entries)
    return out


# ---------------------------------------------------------------- 健康记录

def health():
    return jload(HEALTH, {'version': 1, 'rules': {'definite_failures': sorted(DEFINITE), 'retire_after': f'连续两轮明确失败且相隔>={MIN_GAP_DAYS}天'}, 'runs': [], 'live': {}, 'vod': {}})


def record(h, section, key, meta, date, status, reason, extra=None):
    item = h[section].setdefault(key, {})
    item.update(meta)
    hist = [r for r in item.get('history', []) if r[0] != date]
    hist.append([date, status, reason] + ([extra] if extra is not None else []))
    item['history'] = sorted(hist)[-HISTORY_KEEP:]


def should_retire(hist):
    if len(hist) < 2:
        return False
    a, b = hist[-2], hist[-1]
    gap = (datetime.date.fromisoformat(b[0]) - datetime.date.fromisoformat(a[0])).days
    return a[1] == 'failed' and b[1] == 'failed' and a[2] in DEFINITE and b[2] in DEFINITE and gap >= MIN_GAP_DAYS


# ---------------------------------------------------------------- 预检与解码

def is_media(d):
    return d.startswith((b'FLV', b'\x1aE\xdf\xa3')) or d[4:8] in (b'ftyp', b'styp', b'moof') or (len(d) > 376 and d[0] == d[188] == d[376] == 71)


async def _fetch(aiohttp, s, url, headers, timeout, limit=65536):
    async with s.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout, connect=5, sock_read=5), allow_redirects=True, max_redirects=6) as r:
        if r.status >= 400:
            return r.status, str(r.url), b''
        data = bytearray()
        async for c in r.content.iter_chunked(16384):
            data.extend(c)
            if len(data) >= limit:
                break
        return r.status, str(r.url), bytes(data[:limit])


async def _probe(aiohttp, s, url, headers, timeout, depth=0):
    if depth > 3:
        return 'unverified', 'playlist_depth'
    code, final, data = await _fetch(aiohttp, s, url, headers, timeout)
    if code >= 400:
        return ('unverified' if code in (401, 403, 407, 429, 451) else 'failed'), 'http_%d' % code
    if is_media(data):
        return 'passed', 'media_bytes'
    if data.lstrip(b'\xef\xbb\xbf\r\n ').startswith(b'#EXTM3U'):
        text = data.decode('utf8', 'replace')
        links = [x.strip() for x in text.splitlines() if x.strip() and not x.startswith('#')]
        if not links:
            return 'failed', 'empty_playlist'
        if '#EXT-X-STREAM-INF' in text:
            return await _probe(aiohttp, s, urllib.parse.urljoin(final, links[0]), headers, timeout, depth + 1)
        keys = re.findall(r'#EXT-X-KEY:.*?URI="([^"]+)"', text)
        for k in keys[:1]:
            if ':' in k and not k.startswith(('http:', 'https:')):
                return 'unverified', 'special_key_scheme'
            kc, _, kb = await _fetch(aiohttp, s, urllib.parse.urljoin(final, k), headers, timeout, 1024)
            if kc >= 400 or len(kb) != 16:
                return 'unverified', 'key_unavailable'
        code, _, seg = await _fetch(aiohttp, s, urllib.parse.urljoin(final, links[-2] if len(links) > 1 else links[0]), headers, timeout, 49152)
        if code >= 400:
            return ('unverified' if code in (401, 403, 429) else 'failed'), 'segment_http_%d' % code
        if is_media(seg) or (keys and len(seg) >= 16384 and not seg.lstrip().startswith((b'<', b'{'))):
            return 'passed', 'hls_segment'
        return 'unverified', 'unknown_segment_format'
    return 'failed', 'not_media'


def probe_all(unique, log):
    aiohttp, _ = deps()
    done = {}
    if log.exists():
        for line in log.read_text('utf8').splitlines():
            try:
                r = json.loads(line); done[r['key']] = r
            except json.JSONDecodeError:
                pass

    async def main():
        sem = asyncio.Semaphore(48); hosts = collections.defaultdict(lambda: asyncio.Semaphore(6))
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=70, ttl_dns_cache=300), trust_env=True) as s:
            async def one(k, e, attempt):
                url = e['url']; host = host_of(url)
                try:
                    v6 = ipaddress.ip_address(host).version == 6
                except ValueError:
                    v6 = False
                if v6:
                    st = ('unverified', 'ipv6_not_validated')
                elif not url.startswith(('http://', 'https://')):
                    st = ('unverified', 'unsupported_protocol')
                else:
                    async with hosts[host], sem:
                        try:
                            st = await _probe(aiohttp, s, url, e['headers'], 9 if attempt == 1 else 13)
                        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, OSError) as err:
                            st = ('unverified', type(err).__name__)
                r = {'key': k, 'status': st[0], 'reason': st[1], 'attempt': attempt}
                done[k] = r
                with log.open('a', encoding='utf8') as f:
                    f.write(json.dumps(r) + '\n')
            await asyncio.gather(*(one(k, e, 1) for k, e in unique.items() if k not in done))
            retry = [k for k, r in done.items() if k in unique and r['status'] != 'passed' and r['attempt'] == 1 and r['reason'] not in ('ipv6_not_validated', 'unsupported_protocol')]
            print(json.dumps({'probe_retry': len(retry)}), flush=True)
            await asyncio.gather(*(one(k, unique[k], 2) for k in retry))
    asyncio.run(main())
    return done


def decode(url, headers, logdir=None, tag='', attempts=2):
    _, iff = deps()
    ffmpeg = iff.get_ffmpeg_exe(); trials = []
    for n in range(1, attempts + 1):
        args = [ffmpeg, '-nostdin', '-hide_banner', '-loglevel', 'warning', '-nostats', '-threads', '1', '-filter_threads', '1',
                '-rw_timeout', '7000000', '-analyzeduration', '6000000', '-probesize', '6000000',
                '-headers', ''.join(k + ': ' + v + '\r\n' for k, v in headers.items()),
                '-i', url, '-map', '0:v:0', '-map', '0:a:0?', '-t', '5', '-threads', '1', '-progress', 'pipe:1', '-f', 'null', '-']
        try:
            r = subprocess.run(args, capture_output=True, timeout=32)
            err = r.stderr.decode('utf8', 'replace'); out = r.stdout.decode('utf8', 'replace'); code = r.returncode
        except subprocess.TimeoutExpired as e:
            err = (e.stderr or b'').decode('utf8', 'replace'); out = (e.stdout or b'').decode('utf8', 'replace'); code = None
        frames = max([int(x) for x in re.findall(r'^frame=(\d+)', out, re.M)] or [0])
        bad = sorted(set(BAD_DECODE.findall(err)))
        ok = code == 0 and frames >= 25 and not bad
        trials.append({'n': n, 'exit': code, 'frames': frames, 'errors': bad, 'passed': ok})
        if logdir:
            (logdir / f'{tag}-decode-{n}.log').write_text(err, encoding='utf8')
        if not ok:
            break
    return {'passed': len(trials) == attempts and all(t['passed'] for t in trials), 'trials': trials}


# ---------------------------------------------------------------- 命令

def cmd_snapshot():
    WORK.mkdir(parents=True, exist_ok=True)
    target = WORK / 'baseline.zip'
    files = ['profile-c.json', 'profiles.json', 'PROFILE-C.md'] + [str(p.relative_to(ROOT)).replace('\\', '/') for p in (ROOT / 'assets/c').rglob('*') if p.is_file() and '__pycache__' not in p.parts]
    with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as z:
        for f in files:
            z.write(ROOT / f, f)
    hashes = {f: hashlib.sha256((ROOT / f).read_bytes()).hexdigest() for f in files}
    head = subprocess.run(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
    jsave(WORK / 'baseline.json', {'date': TODAY, 'commit': head, 'files': hashes})
    print(json.dumps({'snapshot': str(target), 'files': len(files), 'commit': head}, ensure_ascii=False))


def cmd_seed_legacy():
    """把 2026-11-21 对原直播的逐条预检导入为上一轮（只取 C 中仍存在的条目）。"""
    src = ROOT.parent / '.integration_20261121/live/existing/probe.jsonl'
    final = {}
    for line in src.read_text('utf8').splitlines():
        r = json.loads(line); final[r['key']] = r  # 后写的（重试）覆盖
    h = health(); n = 0
    entries = {e['key']: e for e in inventory()}
    for k, r in final.items():
        if k not in entries:
            continue
        e = entries[k]
        status, reason = r['status'], r['reason']
        if status == 'failed' and reason.startswith(('http_401', 'http_403', 'http_429', 'segment_http_403')):
            status = 'unverified'  # 按现行规则，403/429 不判失效
        if status == 'passed':
            status = 'probe_passed'
        record(h, 'live', k, {'name': e['name'], 'list': e['list'], 'host': host_of(e['url'])}, '2026-11-21', status, reason)
        n += 1
    h['runs'] = [r for r in h['runs'] if r.get('date') != '2026-11-21'] + [{'date': '2026-11-21', 'kind': 'live', 'source': 'legacy .integration_20261121 预检（未解码）', 'entries': n}]
    h['runs'].sort(key=lambda r: (r['date'], r['kind']))
    jsave(HEALTH, h)
    print(json.dumps({'seeded': n}))


def cmd_live_check(decode_on=True):
    WORK.mkdir(parents=True, exist_ok=True)
    entries = inventory()
    unique = {e['key']: e for e in entries}
    print(json.dumps({'entries': len(entries), 'unique_requests': len(unique)}), flush=True)
    probes = probe_all(unique, WORK / 'live-probe.jsonl')
    dec_log = WORK / 'live-decode.jsonl'
    decoded = {}
    if dec_log.exists():
        for line in dec_log.read_text('utf8').splitlines():
            try:
                r = json.loads(line); decoded[r['key']] = r
            except json.JSONDecodeError:
                pass
    if decode_on:
        logdir = WORK / 'decode-logs'; logdir.mkdir(exist_ok=True)
        locks = collections.defaultdict(lambda: threading.Semaphore(3)); wlock = threading.Lock()
        todo = [k for k, r in probes.items() if k in unique and r['status'] == 'passed' and k not in decoded]
        print(json.dumps({'decode_todo': len(todo)}), flush=True)

        def one(k):
            e = unique[k]
            with locks[host_of(e['url'])]:
                r = decode(e['url'], e['headers'], logdir, k[:16])
            r['key'] = k
            with wlock:
                decoded[k] = r
                with dec_log.open('a', encoding='utf8') as f:
                    f.write(json.dumps(r) + '\n')
                if len(decoded) % 100 == 0:
                    print(json.dumps({'decoded': len(decoded)}), flush=True)
        with concurrent.futures.ThreadPoolExecutor(24) as pool:
            list(pool.map(one, todo))
    h = health(); cnt = collections.Counter()
    for k, e in unique.items():
        p = probes.get(k, {'status': 'unverified', 'reason': 'not_checked'})
        status, reason = p['status'], p['reason']
        if status == 'passed':
            d = decoded.get(k)
            if d is None:
                status = 'probe_passed'
            elif d['passed']:
                status, reason = 'ok', 'two_decodes_passed'
            else:
                status, reason = 'decode_failed', 'decode:' + ','.join(d['trials'][-1]['errors'] or ['frames_%d' % d['trials'][-1]['frames']])
        record(h, 'live', k, {'name': e['name'], 'list': e['list'], 'host': host_of(e['url'])}, TODAY, status, reason)
        cnt[status] += 1
    h['runs'] = [r for r in h['runs'] if not (r.get('date') == TODAY and r.get('kind') == 'live')] + [{'date': TODAY, 'kind': 'live', 'entries': len(unique), 'status': dict(cnt), 'decoded': decode_on}]
    h['runs'].sort(key=lambda r: (r['date'], r['kind']))
    jsave(HEALTH, h)
    jsave(WORK / 'live-summary.json', {'date': TODAY, 'status': dict(cnt), 'reasons': dict(collections.Counter(probes[k]['reason'] for k in unique if k in probes))})
    print(json.dumps({'live_status': dict(cnt)}, ensure_ascii=False))


def _vod_url(api, params):
    sep = '&' if '?' in api else '?'
    return api + sep + urllib.parse.urlencode(params)


def cmd_vod_check():
    import urllib.request, ssl
    WORK.mkdir(parents=True, exist_ok=True)
    cfg = jload(PROFILE); h = health(); out = {}; cnt = collections.Counter()
    sites = [s for s in cfg['sites'] if s.get('type') == 1 and str(s.get('api', '')).startswith('http')]
    ctx = ssl.create_default_context()

    def get(url, headers):
        req = urllib.request.Request(url, headers=dict({'User-Agent': 'Mozilla/5.0'}, **headers))
        try:
            with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
                return r.status, r.read(2_000_000)
        except urllib.error.HTTPError as e:
            return e.code, b''

    def one(s):
        hdr = s.get('header') or {}
        try:
            code, body = get(_vod_url(s['api'], {'ac': 'detail', 'pg': 1}), hdr)
        except Exception as e:  # 网络类错误一律未验证
            return s, ('unverified', type(e).__name__, None)
        if code >= 400:
            return s, (('unverified' if code in (401, 403, 429) else 'failed'), 'http_%d' % code, None)
        try:
            data = json.loads(body.decode('utf-8-sig', 'replace'))
            items = data.get('list') or []
        except Exception:
            return s, ('unverified', 'non_json_response', None)
        if not items:
            return s, ('unverified', 'empty_list', None)
        sample = None
        for it in items[:6]:
            for grp in str(it.get('vod_play_url', '')).split('$$$'):
                for ep in grp.split('#'):
                    u = ep.split('$')[-1].strip()
                    if u.startswith('http') and '.m3u8' in u:
                        sample = (it.get('vod_name', ''), u); break
                if sample: break
            if sample: break
        if not sample:
            return s, ('unverified', 'no_m3u8_sample', None)
        d = decode(sample[1], {'User-Agent': 'Mozilla/5.0'})
        return s, (('ok', 'sample_two_decodes', sample[0]) if d['passed'] else ('decode_failed', 'sample_decode_failed', sample[0]))

    with concurrent.futures.ThreadPoolExecutor(12) as pool:
        for s, (st, reason, sample) in pool.map(one, sites):
            key = s.get('key') or hashlib.sha256(s['api'].encode()).hexdigest()[:16]
            record(h, 'vod', key, {'name': s.get('name', ''), 'host': host_of(s['api'])}, TODAY, st, reason, sample)
            out[key] = {'name': s.get('name'), 'status': st, 'reason': reason, 'sample': sample}; cnt[st] += 1
    h['runs'] = [r for r in h['runs'] if not (r.get('date') == TODAY and r.get('kind') == 'vod')] + [{'date': TODAY, 'kind': 'vod', 'sites': len(sites), 'status': dict(cnt), 'scope': 'type=1 JSON 直接接口；插件/Python/XML 源未检测'}]
    h['runs'].sort(key=lambda r: (r['date'], r['kind']))
    jsave(HEALTH, h); jsave(WORK / 'vod-results.json', out)
    print(json.dumps({'vod_status': dict(cnt)}, ensure_ascii=False))


def cmd_upstream():
    """只报告上游变化，不自动合并（新增线路需要另行解码和身份核对）。"""
    import urllib.request
    src = jload(ROOT / 'sources.json'); cfg = jload(PROFILE)
    used = {source_path(l) for l in cfg['lives']}
    report = []
    for f in src['files']:
        if f['path'] not in used or not f.get('source'):
            continue
        local_urls = {re.split(r'[$|]', x.strip().split(',', 1)[-1])[0] for x in (ROOT / f['path']).read_text('utf-8-sig').splitlines() if '://' in x}
        try:
            req = urllib.request.Request(f['source'], headers={'User-Agent': 'Mozilla/5.0'})
            body = urllib.request.urlopen(req, timeout=20).read().decode('utf-8-sig', 'replace')
        except Exception as e:
            report.append({'path': f['path'], 'host': host_of(f['source']), 'status': 'unverified', 'reason': type(e).__name__}); continue
        up = {re.split(r'[$|]', x.strip().split(',', 1)[-1])[0] for x in body.splitlines() if '://' in x}
        report.append({'path': f['path'], 'host': host_of(f['source']), 'status': 'fetched', 'upstream_urls': len(up), 'local_urls': len(local_urls), 'new_upstream': len(up - local_urls), 'gone_upstream': len(local_urls - up)})
    WORK.mkdir(parents=True, exist_ok=True); jsave(WORK / 'upstream.json', report)
    print(json.dumps(report, ensure_ascii=False, indent=1))


def cmd_build():
    cfg = jload(PROFILE); h = health(); LIVE_OUT.mkdir(parents=True, exist_ok=True)
    retired = []; summary = []
    new_lives = []
    for live in cfg['lives']:
        rel = source_path(live)
        lines, entries, m3u = parse_list(rel, live)
        drop = {e['key'] for e in entries if should_retire(h['live'].get(e['key'], {}).get('history', []))}
        kept_lines = list(lines); removed = 0
        if drop:
            by_line = collections.defaultdict(list)
            for e in entries:
                by_line[e['line']].append(e)
            for ln, es in by_line.items():
                gone = [e for e in es if e['key'] in drop]
                if not gone:
                    continue
                removed += len(gone)
                for e in gone:
                    retired.append({'list': rel, 'name': e['name'], 'group': e['group'], 'host': host_of(e['url']), 'key': e['key'], 'history': h['live'][e['key']]['history']})
                left = [e['raw'] for e in es if e['key'] not in drop]
                if left:  # 同一行多条线路：只去掉失效的那段
                    prefix = '' if m3u else lines[ln].split(',', 1)[0] + ','
                    kept_lines[ln] = prefix + '#'.join(left)
                else:
                    start = es[0]['block']
                    for j in range(start, ln + 1):
                        kept_lines[j] = None
        out_name = pathlib.PurePosixPath(rel).name
        if rel.startswith('vendor/'):
            out_name = rel.split('/')[-2] + '-' + out_name
        out = LIVE_OUT / out_name
        out.write_text('\n'.join(x for x in kept_lines if x is not None) + '\n', encoding='utf8', newline='\n')
        nl = dict(live); nl['_source'] = rel
        nl['url'] = OWN + BRANCH + '/assets/c/live/' + urllib.parse.quote(out_name)
        new_lives.append(nl)
        summary.append({'name': live.get('name'), 'source': rel, 'output': 'assets/c/live/' + out_name, 'entries': len(entries), 'retired': removed})
    # _source 是维护字段，客户端会忽略；保留它以便下一轮追溯原始清单
    cfg['lives'] = new_lives
    PROFILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + '\n', encoding='utf8', newline='\n')
    jsave(RETIRED, {'date': TODAY, 'rule': h['rules']['retire_after'] + '；失效原因限 ' + '、'.join(sorted(DEFINITE)), 'note': '原始清单未修改；条目恢复后下一轮 build 会自动回到 C。', 'entries': retired})
    jsave(WORK / 'build-summary.json', summary)
    print(json.dumps({'lists': summary, 'retired_total': len(retired)}, ensure_ascii=False, indent=1))


def c_delivery_files():
    cfg = jload(PROFILE)
    files = {'profile-c.json', 'profiles.json', 'PROFILE-C.md', 'tools/c_update.py'}
    files |= {str(p.relative_to(ROOT)).replace('\\', '/') for p in (ROOT / 'assets/c').rglob('*') if p.is_file() and '__pycache__' not in p.parts}
    text = json.dumps(cfg, ensure_ascii=False)
    for m in re.finditer(re.escape(OWN + BRANCH + '/') + r'''[^\s"'`<>\\;]+''', text):
        rel = urllib.parse.unquote(m[0][len(OWN + BRANCH + '/'):].split('?')[0])
        if (ROOT / rel).is_file():
            files.add(rel)
    return sorted(files)


def cmd_manifest():
    old = jload(ROOT / 'assets/c/manifest.json', {'files': []})
    order = [f['path'] for f in old['files']]
    files = c_delivery_files()
    files = [f for f in order if f in files] + [f for f in files if f not in order and f != 'assets/c/manifest.json']
    items = []
    for f in files:
        b = (ROOT / f).read_bytes().replace(b'\r\n', b'\n')  # 按 Git LF 内容计算
        items.append({'path': f, 'sha256': hashlib.sha256(b).hexdigest()})
    jsave(ROOT / 'assets/c/manifest.json', dict(old, files=items))
    print(json.dumps({'manifest_files': len(items)}))


def cmd_online_check():
    import urllib.request
    m = jload(ROOT / 'assets/c/manifest.json'); bad = []
    for f in m['files'] + [{'path': 'assets/c/manifest.json', 'sha256': hashlib.sha256((ROOT / 'assets/c/manifest.json').read_bytes().replace(b'\r\n', b'\n')).hexdigest()}]:
        url = OWN + BRANCH + '/' + urllib.parse.quote(f['path'])
        try:
            body = urllib.request.urlopen(urllib.request.Request(url, headers={'Cache-Control': 'no-cache'}), timeout=30).read()
            if hashlib.sha256(body).hexdigest() != f['sha256']:
                bad.append({'path': f['path'], 'reason': 'hash_mismatch'})
        except Exception as e:
            bad.append({'path': f['path'], 'reason': type(e).__name__})
    print(json.dumps({'checked': len(m['files']) + 1, 'mismatch': bad}, ensure_ascii=False, indent=1))
    sys.exit(bool(bad))


if __name__ == '__main__':
    cmds = {'snapshot': cmd_snapshot, 'seed-legacy': cmd_seed_legacy, 'live-check': cmd_live_check, 'vod-check': cmd_vod_check,
            'upstream': cmd_upstream, 'build': cmd_build, 'manifest': cmd_manifest, 'online-check': cmd_online_check}
    if len(sys.argv) < 2 or sys.argv[1] not in cmds:
        print(__doc__); sys.exit(2)
    if sys.argv[1] == 'live-check' and '--no-decode' in sys.argv:
        cmd_live_check(False)
    else:
        cmds[sys.argv[1]]()
