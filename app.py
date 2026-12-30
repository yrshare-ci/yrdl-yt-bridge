"""YR bridge: YouTube formats + muxed downloads, served from an unblocked host."""
import json
import os
import re
import subprocess
import threading
import urllib.parse
import urllib.request
import zlib

INV = os.environ.get('INV_HOST', 'yt.chocolatemoo53.com')
KEY = os.environ.get('BRIDGE_KEY', '')
FF = '/tmp/ffmpeg'
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')
_lock = threading.Lock()


def ensure_ffmpeg():
    with _lock:
        if os.path.exists(FF) and os.path.getsize(FF) > 1000000:
            return FF
        url = ('https://github.com/eugeneware/ffmpeg-static/releases/latest/download/'
               'ffmpeg-linux-x64.gz')
        req = urllib.request.Request(url, headers={'User-Agent': UA})
        data = urllib.request.urlopen(req, timeout=240).read()
        with open(FF, 'wb') as f:
            f.write(zlib.decompress(data))
        os.chmod(FF, 0o755)
        return FF


def fetch_info(vid, host=None):
    url = 'https://%s/api/v1/videos/%s?local=true' % (host or INV, urllib.parse.quote(vid))
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept': 'application/json'})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def num(v):
    s = re.sub(r'[^0-9]', '', str(v or ''))
    return int(s) if s else 0


def build_formats(info):
    adaptive = [f for f in (info.get('adaptiveFormats') or []) if f.get('url')]
    audios = sorted([f for f in adaptive if 'audio/mp4' in (f.get('type') or '')],
                    key=lambda f: -num(f.get('bitrate')))
    audio = audios[0] if audios else None
    asize = num(audio.get('contentLength') or audio.get('size')) if audio else 0
    out, seen = [], set()
    for f in info.get('formatStreams') or []:
        if not f.get('url') or 'mp4' not in (f.get('type') or ''):
            continue
        h = num(f.get('qualityLabel') or f.get('resolution'))
        if not h or h in seen or h > 1080:
            continue
        seen.add(h)
        out.append({'height': h, 'video': f['url'], 'audio': None,
                    'size': num(f.get('contentLength') or f.get('size'))})
    if audio:
        best = {}
        for f in adaptive:
            if 'video/mp4' not in (f.get('type') or ''):
                continue
            h = num(f.get('qualityLabel') or f.get('resolution'))
            if not h or h < 144 or h > 1080 or h in seen:
                continue
            size = num(f.get('contentLength') or f.get('size'))
            if h not in best or size > best[h]['size']:
                best[h] = {'height': h, 'video': f['url'], 'audio': audio['url'],
                           'size': size + asize}
        out.extend(best.values())
    out.sort(key=lambda x: x['height'])
    return out


def probe(url):
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept': '*/*'})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            chunk = r.read(2048)
            return {'status': r.status, 'bytes': len(chunk), 'head': chunk[:80].decode('utf-8', 'ignore')}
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
        info = fetch_info(vid, (q.get('inv') or [None])[0])
    except Exception as e:
        return json_response(start_response, '502 Bad Gateway', {'error': str(e)[:160]})
    formats = build_formats(info)
    if path == '/formats':
        return json_response(start_response, '200 OK', {
            'ok': True, 'id': vid, 'title': info.get('title') or '',
            'duration': num(info.get('lengthSeconds')), 'formats': formats,
        })
    if path == '/download':
        want = num((q.get('h') or ['0'])[0])
        pick = next((f for f in formats if f['height'] == want), None)
        if not pick:
            return json_response(start_response, '404 Not Found', {'error': 'no_quality'})
        try:
            ff = ensure_ffmpeg()
        except Exception as e:
            return json_response(start_response, '502 Bad Gateway', {'error': 'ffmpeg ' + str(e)[:120]})
        args = [ff, '-hide_banner', '-loglevel', 'error', '-user_agent', UA, '-i', pick['video']]
        if pick['audio']:
            args += ['-user_agent', UA, '-i', pick['audio'], '-c', 'copy',
                     '-map', '0:v:0', '-map', '1:a:0']
        else:
            args += ['-c', 'copy']
        args += ['-movflags', 'frag_keyframe+empty_moov+default_base_moof', '-f', 'mp4', 'pipe:1']
        p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        start_response('200 OK', [('Content-Type', 'video/mp4')])

        def gen():
            try:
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
    return json_response(start_response, '404 Not Found', {'error': 'not_found'})
