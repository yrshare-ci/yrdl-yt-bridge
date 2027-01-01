"""YR bridge: YouTube formats + muxed downloads, served from a host YouTube allows."""
import io
import json
import os
import re
import subprocess
import sys
import time
import threading
import urllib.error
import urllib.parse
import urllib.request
import shutil
import tarfile
import tempfile
import zipfile
import zlib

INV = os.environ.get('INV_HOST', 'yt.chocolatemoo53.com')
KEY = os.environ.get('BRIDGE_KEY', '')
HERE = os.path.dirname(os.path.abspath(__file__))
FF = os.path.join(HERE, 'ffmpeg')
FF_TMP = '/tmp/ffmpeg'
DENO_DIR = '/tmp/deno'
_deno_lock = threading.Lock()
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')
HEIGHTS = [360, 480, 720, 1080]
# سقف الجودة: 1080p بيطلع ملف ٨٤ ميجا واللزق بتاعه بيوصل ذاكرة النسخة
# المجانية للسقف فالسيرفر بيعيد التشغيل. 720p بيطلع ٣٠ ميجا وبيخلص بأمان.
MAX_HEIGHT = 720
_lock = threading.Lock()


def ffmpeg_works(path):
    try:
        r = subprocess.run([path, '-version'], capture_output=True, timeout=25)
        return r.returncode == 0 and b'ffmpeg version' in (r.stdout or b'')
    except Exception:
        return False


def ensure_ffmpeg():
    """Static ffmpeg for this container. The ffmpeg-static build segfaults on
    Render (rc -11), so we take the johnvansickle static build instead."""
    with _lock:
        for cand in (FF, FF_TMP):
            try:
                if os.path.exists(cand) and os.path.getsize(cand) > 1000000:
                    if not os.access(cand, os.X_OK):
                        os.chmod(cand, 0o755)
                    if ffmpeg_works(cand):
                        return cand
                    os.remove(cand)
            except Exception:
                pass
        url = ('https://johnvansickle.com/ffmpeg/releases/'
               'ffmpeg-release-amd64-static.tar.xz')
        req = urllib.request.Request(url, headers={'User-Agent': UA})
        data = urllib.request.urlopen(req, timeout=600).read()
        tf = tarfile.open(fileobj=io.BytesIO(data), mode='r:xz')
        picked = None
        for m in tf.getmembers():
            if m.isfile() and m.name.endswith('/ffmpeg'):
                picked = m
                break
        if not picked:
            raise RuntimeError('no ffmpeg in archive')
        src = tf.extractfile(picked)
        with open(FF_TMP, 'wb') as f:
            while True:
                chunk = src.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
        os.chmod(FF_TMP, 0o755)
        if not ffmpeg_works(FF_TMP):
            try:
                os.remove(FF_TMP)
            except Exception:
                pass
            raise RuntimeError('downloaded ffmpeg does not run on this host')
        return FF_TMP


def ensure_deno():
    """Deno lets yt-dlp solve YouTube's JS challenges, which is what unlocks
    the higher adaptive formats. Downloaded once per instance."""
    with _deno_lock:
        exe = os.path.join(DENO_DIR, 'deno')
        if os.path.exists(exe) and os.path.getsize(exe) > 1000000:
            return exe
        os.makedirs(DENO_DIR, exist_ok=True)
        url = ('https://github.com/denoland/deno/releases/latest/download/'
               'deno-x86_64-unknown-linux-gnu.zip')
        req = urllib.request.Request(url, headers={'User-Agent': UA})
        data = urllib.request.urlopen(req, timeout=300).read()
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            z.extractall(DENO_DIR)
        os.chmod(exe, 0o755)
        return exe


# ---- كاش الملف الملزوق ----
# قبل كده كل طلب تحميل كان بيعيد الجلب واللزق من الأول (٤٢ ثانية)، لأن الملف
# المؤقت كان بيتمسح بعد ما الاتصال يقفل. دلوقتي الملف بيفضل على الديسك بنفس
# الاسم، فالتشغيل التاني بيرجّع الملف زي ما هو في أقل من ثانية.
VCACHE_DIR = '/tmp/vcache'
VCACHE_TTL = 6 * 60 * 60
VCACHE_CAP = 250 * 1024 * 1024
# الملفات الكبيرة مش بنكاشها: الكاش على الديسك، والملف الكبير بياكل مساحة
# من غير فايدة. 720p عندنا ٣٠ ميجا.
VCACHE_MAX_FILE = 60 * 1024 * 1024


MUX_LOCK = threading.Lock()


def vcache_path(vid, h):
    return os.path.join(VCACHE_DIR, re.sub(r'[^A-Za-z0-9_-]', '_', vid) + '_' + str(h) + '.mp4')


def vcache_get(vid, h):
    p = vcache_path(vid, h)
    try:
        if os.path.exists(p) and os.path.getsize(p) > 100000:
            if time.time() - os.path.getmtime(p) < VCACHE_TTL:
                os.utime(p, None)
                return p
            os.remove(p)
    except Exception:
        pass
    return None


def vcache_evict():
    try:
        files = []
        total = 0
        for name in os.listdir(VCACHE_DIR):
            fp = os.path.join(VCACHE_DIR, name)
            try:
                st = os.stat(fp)
            except Exception:
                continue
            files.append((st.st_mtime, st.st_size, fp))
            total += st.st_size
        files.sort()
        for mt, sz, fp in files:
            if total <= VCACHE_CAP:
                break
            try:
                os.remove(fp)
                total -= sz
            except Exception:
                pass
    except Exception:
        pass


def num(v):
    s = re.sub(r'[^0-9]', '', str(v or ''))
    return int(s) if s else 0


CACHE = {}
CACHE_TTL = 2 * 60 * 60
CACHE_DIR = '/tmp/ycache'


def _ckey(vid, client=''):
    return re.sub(r'[^A-Za-z0-9_-]', '_', vid + '|' + client)


def cache_get(vid, client=''):
    key = vid + '|' + client
    hit = CACHE.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]
    try:
        path = os.path.join(CACHE_DIR, _ckey(vid, client) + '.json')
        if os.path.exists(path) and time.time() - os.path.getmtime(path) < CACHE_TTL:
            with open(path) as f:
                obj = json.load(f)
            CACHE[key] = (time.time(), obj)
            return obj
    except Exception:
        pass
    return None


def cache_put(vid, client, obj):
    CACHE[vid + '|' + client] = (time.time(), obj)
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(os.path.join(CACHE_DIR, _ckey(vid, client) + '.json'), 'w') as f:
            json.dump(obj, f)
    except Exception:
        pass


def yt_extract(vid, client=''):
    key = vid + '|' + client
    hit = CACHE.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]
    ensure_deno()
    env = dict(os.environ)
    env['PATH'] = DENO_DIR + ':' + env.get('PATH', '')
    env['DENO_DIR'] = '/tmp/deno-cache'
    cmd = [sys.executable, '-m', 'yt_dlp', '-J', '--no-warnings', '--no-playlist',
           '--js-runtimes', 'deno', '--remote-components', 'ejs:github']
    if client:
        cmd += ['--extractor-args', 'youtube:player_client=' + client]
    cmd.append('https://www.youtube.com/watch?v=' + vid)
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=20, env=env)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or 'yt_dlp failed')[-300:])
    info = json.loads(p.stdout)
    if CACHE.__len__() > 40:
        CACHE.clear()
    CACHE[key] = (time.time(), info)
    return info


def yt_formats(info):
    adaptive = info.get('formats') or []
    audios = [f for f in adaptive
              if f.get('acodec') not in (None, 'none') and f.get('vcodec') in (None, 'none')]
    audios.sort(key=lambda f: -num(f.get('abr') or f.get('tbr') or 0))
    audio = audios[0] if audios else None
    asize = num(audio.get('filesize') or audio.get('filesize_approx')) if audio else 0
    best = {}
    for f in adaptive:
        if f.get('vcodec') in (None, 'none'):
            continue
        h = int(f.get('height') or 0)
        if h not in HEIGHTS:
            continue
        size = num(f.get('filesize') or f.get('filesize_approx'))
        cur = best.get(h)
        if not cur or size > cur['size']:
            best[h] = {
                'height': h,
                'video': f.get('url') or '',
                'audio': (audio.get('url') if audio else None),
                'size': size + asize,
                'vsize': size,
                'asize': asize,
                'vc': f.get('vcodec') or '',
                'ac': (audio.get('acodec') if audio else '') or '',
                'dur': float(info.get('duration') or 0),
                'ext': f.get('ext') or 'mp4',
            }
    out = [v for v in best.values() if v['video']]
    out.sort(key=lambda x: x['height'])
    # الملف الواحد اللي فيه صوت وصورة (٣٦٠p عند يوتيوب). بنستخدمه كخطة بديلة
    # لو المتصفح مش عارف يلزق المسارين، أو لو الصوت والصورة اختلفوا.
    prog = [f for f in adaptive
            if f.get('acodec') not in (None, 'none') and f.get('vcodec') not in (None, 'none')]
    prog.sort(key=lambda f: int(f.get('height') or 0))
    if prog:
        p0 = prog[-1]
        out.append({
            'height': int(p0.get('height') or 0),
            'video': p0.get('url') or '',
            'audio': None,
            'size': num(p0.get('filesize') or p0.get('filesize_approx')),
            'vsize': num(p0.get('filesize') or p0.get('filesize_approx')),
            'asize': 0,
            'vc': p0.get('vcodec') or '',
            'ac': p0.get('acodec') or '',
            'dur': float(info.get('duration') or 0),
            'prog': True,
            'ext': p0.get('ext') or 'mp4',
        })
    return out


def probe(url):
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept': '*/*'})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            chunk = r.read(2048)
            return {'status': r.status, 'bytes': len(chunk),
                    'head': chunk[:80].decode('utf-8', 'ignore')}
    except Exception as e:
        return {'error': type(e).__name__ + ': ' + str(e)[:160]}


def json_response(start_response, status, obj):
    body = json.dumps(obj, ensure_ascii=False).encode()
    start_response(status, [('Content-Type', 'application/json; charset=utf-8'),
                            ('Content-Length', str(len(body)))])
    return [body]


BUILD = 'v15-one-shot'


def run(cmd, timeout=120):
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return {'rc': p.returncode, 'ms': int((time.time() - t0) * 1000),
                'out': (p.stdout or b'')[:160].decode('utf-8', 'ignore'),
                'err': (p.stderr or b'')[-260:].decode('utf-8', 'ignore')}
    except Exception as e:
        return {'exc': type(e).__name__ + ': ' + str(e)[:140]}


def fetch_to(url, path, chunk=10 << 20, timeout=90):
    """Pull the media bytes ourselves so ffmpeg never touches the network.
    YouTube throttles plain GETs to ~0.25 MB/s, so we range-request in chunks
    (the same trick as yt-dlp's --http-chunk-size)."""
    n = 0
    t0 = time.time()
    with open(path, 'wb') as f:
        while True:
            req = urllib.request.Request(
                url, headers={'User-Agent': UA, 'Accept': '*/*',
                              'Range': 'bytes=%d-%d' % (n, n + chunk - 1)})
            try:
                r = urllib.request.urlopen(req, timeout=timeout)
            except urllib.error.HTTPError as e:
                if e.code == 416:
                    break
                raise
            with r:
                status = getattr(r, 'status', 200)
                got = 0
                while True:
                    c = r.read(1 << 20)
                    if not c:
                        break
                    f.write(c)
                    n += len(c)
                    got += len(c)
            if status == 200 or got < chunk:
                break
    return {'bytes': n, 'ms': int((time.time() - t0) * 1000)}


def yt_verbose(vid, client='', mode=''):
    ensure_deno()
    env = dict(os.environ)
    env['PATH'] = DENO_DIR + ':' + env.get('PATH', '')
    env['DENO_DIR'] = '/tmp/deno-cache'
    ver = subprocess.run([sys.executable, '-m', 'yt_dlp', '--version'],
                         capture_output=True, text=True, timeout=60).stdout.strip()
    cmd = [sys.executable, '-m', 'yt_dlp', '-v', '-J', '--no-warnings', '--no-playlist',
           '--js-runtimes', 'deno', '--remote-components', 'ejs:github']
    if client:
        cmd += ['--extractor-args', 'youtube:player_client=' + client]
    if mode:
        cmd += ['--extractor-args', 'youtube:' + mode]
    cmd.append('https://www.youtube.com/watch?v=' + vid)
    t0 = time.time()
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=240, env=env)
    return {'yt_dlp': ver, 'rc': p.returncode, 'ms': int((time.time() - t0) * 1000),
            'err_tail': (p.stderr or '')[-2500:]}


def warm():
    """Keep-warm target: also makes sure the binaries are already in place."""
    out = {'ok': True, 'build': BUILD}
    try:
        out['ff'] = os.path.getsize(ensure_ffmpeg())
    except Exception as e:
        out['ff_error'] = type(e).__name__ + ': ' + str(e)[:150]
    try:
        out['deno'] = os.path.getsize(ensure_deno())
    except Exception as e:
        out['deno_error'] = type(e).__name__ + ': ' + str(e)[:150]
    return out


def diag(vid=''):
    d = {'build': BUILD, 'cpus': os.cpu_count()}
    try:
        with open('/proc/meminfo') as f:
            d['mem'] = f.readline().strip()
    except Exception:
        d['mem'] = '?'
    try:
        ff = ensure_ffmpeg()
    except Exception as e:
        d['ffmpeg'] = 'ensure failed: ' + str(e)[:200]
        return d
    d['ff'] = ff
    d['ff_size'] = os.path.getsize(ff)
    d['version'] = run([ff, '-version'])
    d['enc'] = run([ff, '-hide_banner', '-loglevel', 'error', '-y', '-f', 'lavfi',
                    '-i', 'testsrc=d=1:s=320x240', '-c:v', 'libx264', '-t', '1', '/tmp/d_a.mp4'])
    d['enc_size'] = os.path.getsize('/tmp/d_a.mp4') if os.path.exists('/tmp/d_a.mp4') else -1
    d['aud'] = run([ff, '-hide_banner', '-loglevel', 'error', '-y', '-f', 'lavfi',
                    '-i', 'sine=d=2', '-c:a', 'aac', '/tmp/d_b.m4a'])
    d['mux_local'] = run([ff, '-hide_banner', '-loglevel', 'error', '-y', '-i', '/tmp/d_a.mp4',
                          '-i', '/tmp/d_b.m4a', '-c', 'copy', '-t', '1', '/tmp/d_m.mp4'])
    d['mux_local_size'] = os.path.getsize('/tmp/d_m.mp4') if os.path.exists('/tmp/d_m.mp4') else -1
    try:
        p = subprocess.Popen([ff, '-hide_banner', '-loglevel', 'error', '-i', '/tmp/d_a.mp4',
                              '-i', '/tmp/d_b.m4a', '-c', 'copy', '-movflags',
                              'frag_keyframe+empty_moov+default_base_moof', '-f', 'mp4', 'pipe:1'],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        first = p.stdout.read(65536)
        d['mux_pipe'] = {'bytes': len(first)}
        try:
            p.kill()
        except Exception:
            pass
    except Exception as e:
        d['mux_pipe'] = {'exc': type(e).__name__ + ': ' + str(e)[:120]}
    if vid:
        try:
            info = yt_extract(vid)
            fm = yt_formats(info)
            pick = next((f for f in fm if f['height'] == 720), (fm[0] if fm else None))
            if pick:
                d['remote'] = run([ff, '-hide_banner', '-loglevel', 'error', '-y',
                                   '-user_agent', UA, '-i', pick['video'], '-t', '1',
                                   '-c', 'copy', '-f', 'mp4', '/tmp/d_r.mp4'], timeout=120)
                d['remote_size'] = os.path.getsize('/tmp/d_r.mp4') if os.path.exists('/tmp/d_r.mp4') else -1
        except Exception as e:
            d['remote_exc'] = type(e).__name__ + ': ' + str(e)[:180]
    return d


def app(environ, start_response):
    path = environ.get('PATH_INFO', '/')
    q = urllib.parse.parse_qs(environ.get('QUERY_STRING', ''))
    if path == '/health':
        return json_response(start_response, '200 OK', {'ok': True, 'build': BUILD})
    if path == '/warm':
        return json_response(start_response, '200 OK', warm())
    if path == '/probe':
        target = (q.get('u') or [''])[0]
        if not target.startswith('https://'):
            return json_response(start_response, '400 Bad Request', {'error': 'bad_url'})
        return json_response(start_response, '200 OK', probe(target))
    if KEY and environ.get('HTTP_X_BRIDGE_KEY') != KEY:
        return json_response(start_response, '403 Forbidden', {'error': 'forbidden'})
    if path == '/diag2':
        v2 = (q.get('v') or [''])[0]
        if not re.match(r'^[A-Za-z0-9_-]{6,20}$', v2):
            return json_response(start_response, '400 Bad Request', {'error': 'bad_id'})
        try:
            return json_response(start_response, '200 OK',
                                 yt_verbose(v2, (q.get('c') or [''])[0], (q.get('m') or [''])[0]))
        except Exception as e:
            return json_response(start_response, '502 Bad Gateway',
                                 {'error': type(e).__name__ + ': ' + str(e)[:200]})
    if path == '/diag':
        return json_response(start_response, '200 OK',
                             diag((q.get('v') or [''])[0] if re.match(r'^[A-Za-z0-9_-]{6,20}$', (q.get('v') or [''])[0]) else ''))
    vid = (q.get('v') or [''])[0]
    if not re.match(r'^[A-Za-z0-9_-]{6,20}$', vid):
        return json_response(start_response, '400 Bad Request', {'error': 'bad_id'})
    client = (q.get('c') or [''])[0]
    payload = cache_get(vid, client)
    if payload is None:
        last = ''
        deadline = time.time() + 45
        for cl in [client] + [c for c in ('tv', 'android_vr', 'mweb') if c != client]:
            if time.time() > deadline:
                break
            try:
                info = yt_extract(vid, cl)
            except Exception as e:
                last = str(e)[:200]
                # «Requested format is not available» يعني يوتيوب رد فعلًا بس
                # مفيش مسارات. تجربة عميل تاني مش هتغيّر حاجة، وبتخلّي
                # المستخدم يستنى ٨٠ ثانية على الفاضي.
                low = last.lower()
                # أي رد نهائي من يوتيوب (رفض، أو مفيش مسارات، أو المحاولة نفسها
                # خدت وقتها) معناه إن العميل التاني مش هيفرق. منفضلش نعيد.
                if ('requested format is not available' in low
                        or 'failed to extract any player response' in low
                        or 'sign in to confirm' in low
                        or 'timed out' in low):
                    break
                time.sleep(1)
                continue
            payload = {'ok': True, 'id': vid, 'title': info.get('title') or '',
                       'duration': num(info.get('duration')), 'formats': yt_formats(info)}
            cache_put(vid, client, payload)
            break
        if payload is None:
            low = (last or '').lower()
            reason = 'bot_check' if ('sign in to confirm' in low or 'cookies for the authentication' in low
                                     or 'login_required' in low or 'not a bot' in low) else 'extract_failed'
            return json_response(start_response, '502 Bad Gateway', {'error': last, 'reason': reason})
    formats = payload['formats']
    if path == '/formats':
        return json_response(start_response, '200 OK', payload)
    if path == '/download':
        want = num((q.get('h') or ['0'])[0])
        # ١٠٨٠p مسموح للمتصفح (اللي بيلزق بنفسه) بس مش للّزق على السيرفر:
        # الملف ٨٤ ميجا واللزق بتاعه بيوقّع النسخة المجانية.
        if want > 720:
            return json_response(start_response, '404 Not Found', {'error': 'no_quality', 'reason': 'too_big_to_mux'})
        pick = next((f for f in formats if f['height'] == want), None)
        if not pick:
            return json_response(start_response, '404 Not Found', {'error': 'no_quality'})
        cached = vcache_get(vid, want)
        steps = {}
        tmp = None
        if cached:
            out = cached
            size = os.path.getsize(cached)
            steps['cache'] = 'hit'
        else:
            try:
              ff = ensure_ffmpeg()
            except Exception as e:
              return json_response(start_response, '502 Bad Gateway',
                                   {'error': 'ffmpeg ' + str(e)[:140]})
            tmp = tempfile.mkdtemp(dir='/tmp')
            vpath = os.path.join(tmp, 'v')
            apath = os.path.join(tmp, 'a')
            out = os.path.join(tmp, 'out.mp4')
            try:
                steps['video'] = fetch_to(pick['video'], vpath)
                if pick['audio']:
                    steps['audio'] = fetch_to(pick['audio'], apath)
            except Exception as e:
                shutil.rmtree(tmp, ignore_errors=True)
                return json_response(start_response, '502 Bad Gateway',
                                     {'error': 'fetch ' + type(e).__name__ + ': ' + str(e)[:140],
                                      'steps': steps})
            args = [ff, '-hide_banner', '-loglevel', 'error', '-y', '-i', vpath]
            if pick['audio']:
                args += ['-i', apath, '-c', 'copy', '-map', '0:v:0', '-map', '1:a:0']
            else:
                args += ['-c', 'copy']
            args += ['-movflags', '+faststart', '-f', 'mp4', out]
            t0 = time.time()
            try:
                p = subprocess.run(args, capture_output=True, timeout=280)
                steps['mux'] = {'rc': p.returncode, 'ms': int((time.time() - t0) * 1000),
                                'err': (p.stderr or b'')[-260:].decode('utf-8', 'ignore')}
            except Exception as e:
                steps['mux'] = {'exc': type(e).__name__ + ': ' + str(e)[:140]}
            size = os.path.getsize(out) if os.path.exists(out) else -1
            if size < 100000:
                steps['out_size'] = size
                steps['ff_size'] = os.path.getsize(ff) if os.path.exists(ff) else -1
                steps['build'] = BUILD
                shutil.rmtree(tmp, ignore_errors=True)
                return json_response(start_response, '502 Bad Gateway',
                                     {'error': 'mux failed', 'steps': steps})
            # بنحرّك الملف الناجح للكاش قبل ما نبدأ نبعت، فالطلب اللي بعده يلاقيه.
            try:
                if size > VCACHE_MAX_FILE:
                    raise ValueError('too_big_to_cache')
                os.makedirs(VCACHE_DIR, exist_ok=True)
                cpath = vcache_path(vid, want)
                os.replace(out, cpath)
                out = cpath
                tmp = None
                steps['cache'] = 'stored'
                vcache_evict()
            except Exception as e:
                steps['cache'] = 'store_failed:' + type(e).__name__

        rng = environ.get('HTTP_RANGE') or ''
        start, end, status = 0, size - 1, '200 OK'
        if rng.startswith('bytes='):
            try:
                a, _, b = rng.split('=', 1)[1].partition('-')
                if a.strip():
                    start = int(a)
                    end = int(b) if b.strip() else size - 1
                elif b.strip():
                    start = max(0, size - int(b))
                    end = size - 1
                start = max(0, min(start, size - 1))
                end = max(start, min(end, size - 1))
                status = '206 Partial Content'
            except Exception:
                start, end, status = 0, size - 1, '200 OK'
        length = end - start + 1
        headers = [('Content-Type', 'video/mp4'),
                   ('Content-Length', str(length)),
                   ('Accept-Ranges', 'bytes'),
                   ('X-Bridge-Build', BUILD),
                   ('X-Bridge-Steps', json.dumps(steps)[:900])]
        if status.startswith('206'):
            headers.append(('Content-Range', 'bytes %d-%d/%d' % (start, end, size)))

        def gen():
            try:
                with open(out, 'rb') as f:
                    f.seek(start)
                    left = length
                    while left > 0:
                        chunk = f.read(min(262144, left))
                        if not chunk:
                            break
                        left -= len(chunk)
                        yield chunk
            finally:
                if tmp:
                    shutil.rmtree(tmp, ignore_errors=True)
        start_response(status, headers)
        return gen()
    return json_response(start_response, 404 and '404 Not Found', {'error': 'not_found'})
