"""YR bridge: YouTube formats + muxed downloads, served from a host YouTube allows."""
import io
import json
import os
import re
import subprocess
import sys
import time
import threading
import urllib.parse
import urllib.request
import tarfile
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


def num(v):
    s = re.sub(r'[^0-9]', '', str(v or ''))
    return int(s) if s else 0


CACHE = {}
CACHE_TTL = 8 * 60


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
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=200, env=env)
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
                'ext': f.get('ext') or 'mp4',
            }
    out = [v for v in best.values() if v['video']]
    out.sort(key=lambda x: x['height'])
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


def app(environ, start_response):
    path = environ.get('PATH_INFO', '/')
    q = urllib.parse.parse_qs(environ.get('QUERY_STRING', ''))
    if path == '/health':
        return json_response(start_response, '200 OK', {'ok': True})
    if path == '/probe':
        target = (q.get('u') or [''])[0]
        if not target.startswith('https://'):
            return json_response(start_response, '400 Bad Request', {'error': 'bad_url'})
        return json_response(start_response, '200 OK', probe(target))
    if KEY and environ.get('HTTP_X_BRIDGE_KEY') != KEY:
        return json_response(start_response, '403 Forbidden', {'error': 'forbidden'})
    vid = (q.get('v') or [''])[0]
    if not re.match(r'^[A-Za-z0-9_-]{6,20}$', vid):
        return json_response(start_response, '400 Bad Request', {'error': 'bad_id'})
    try:
        info = yt_extract(vid, (q.get('c') or [''])[0])
    except Exception as e:
        return json_response(start_response, '502 Bad Gateway', {'error': str(e)[:200]})
    formats = yt_formats(info)
    if path == '/formats':
        return json_response(start_response, '200 OK', {
            'ok': True, 'id': vid, 'title': info.get('title') or '',
            'duration': num(info.get('duration')), 'formats': formats,
        })
    if path == '/download':
        want = num((q.get('h') or ['0'])[0])
        pick = next((f for f in formats if f['height'] == want), None)
        if not pick:
            return json_response(start_response, '404 Not Found', {'error': 'no_quality'})
        try:
            ff = ensure_ffmpeg()
        except Exception as e:
            return json_response(start_response, '502 Bad Gateway',
                                 {'error': 'ffmpeg ' + str(e)[:120]})
        args = [ff, '-hide_banner', '-loglevel', 'error', '-user_agent', UA, '-i', pick['video']]
        if pick['audio']:
            args += ['-user_agent', UA, '-i', pick['audio'], '-c', 'copy',
                     '-map', '0:v:0', '-map', '1:a:0']
        else:
            args += ['-c', 'copy']
        args += ['-movflags', 'frag_keyframe+empty_moov+default_base_moof', '-f', 'mp4', 'pipe:1']
        p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        first = p.stdout.read(65536)
        if not first:
            try:
                err = (p.stderr.read() or b'')[:400].decode('utf-8', 'ignore')
            except Exception:
                err = ''
            try:
                p.kill()
            except Exception:
                pass
            return json_response(start_response, '502 Bad Gateway',
                                 {'error': 'ffmpeg: ' + (err or 'no output'),
                                  'rc': p.returncode, 'ff': ff, 'ff_size': os.path.getsize(ff) if os.path.exists(ff) else -1,
                                  'xok': os.access(ff, os.X_OK)})
        start_response('200 OK', [('Content-Type', 'video/mp4')])

        def gen():
            try:
                yield first
                while True:
                    chunk = p.stdout.read(65536)
                    if not chunk:
                        break
                    yield chunk
            finally:
                try:
                    p.kill()
                except Exception:
                    pass
        return gen()
    return json_response(start_response, 404 and '404 Not Found', {'error': 'not_found'})
