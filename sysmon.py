"""管理画面用のサーバー状態の取得(CPU・メモリ・ストレージ・温度)。

負荷をかけないための方針:
  * 常時サンプリングするバックグラウンドタスクは持たない。要求されたときだけ読む。
  * 読むのは /proc・/sys のごく小さなファイルと statvfs だけ(外部コマンド・psutilは使わない)。
  * 結果は CACHE_SECONDS だけ使い回す。管理者が何人開いても、実際の取得は数秒に1回だけ。
  * 履歴はサーバーに溜めない(グラフは管理画面側が開いている間だけ持つ)。
  * CPU使用率は /proc/stat の前回値との差から出す。前回が古いときだけ 0.25秒 待って測り直す
    (await sleep なので他のリクエストは止まらない)。
"""
import asyncio
import glob
import os
import shutil
import time

CACHE_SECONDS = 3.0
STALE_CPU_SECONDS = 20.0          # 前回の測定がこれより古ければ、測り直してから返す
DISK_PATH = os.environ.get('SYSMON_DISK_PATH', '/')

_cache = {'t': 0.0, 'data': None}
_lock = None                      # 最初の呼び出し時に作る(イベントループ外で作らないため)
_prev_cpu = None                  # (total, idle, steal, 取得時刻)

_cgroup_dir = None                # 自プロセスのcgroupのディレクトリ(見つからなければ '')
_temp_paths = None                # 温度ファイルの一覧(最初の1回だけ探す)


def _read(path):
    with open(path, 'r') as f:
        return f.read()


# ---------------------------------------------------------------- CPU
def _read_cpu_times():
    parts = _read('/proc/stat').split('\n', 1)[0].split()[1:]
    v = [int(x) for x in parts[:8]]
    while len(v) < 8:
        v.append(0)
    # user nice system idle iowait irq softirq steal (guest は user に含まれるので足さない)
    total = sum(v)
    idle = v[3] + v[4]
    return total, idle, v[7]


async def _cpu_percent():
    global _prev_cpu
    now = time.monotonic()
    prev = _prev_cpu
    if prev is None or now - prev[3] > STALE_CPU_SECONDS:
        prev = (*_read_cpu_times(), now)
        await asyncio.sleep(0.25)
        now = time.monotonic()
    cur = (*_read_cpu_times(), now)
    _prev_cpu = cur
    dt = cur[0] - prev[0]
    if dt <= 0:
        return None, None
    busy = 100.0 * (1.0 - (cur[1] - prev[1]) / dt)
    steal = 100.0 * (cur[2] - prev[2]) / dt
    return round(max(0.0, min(100.0, busy)), 1), round(max(0.0, min(100.0, steal)), 1)


# ---------------------------------------------------------------- メモリ
def _meminfo():
    info = {}
    for line in _read('/proc/meminfo').splitlines():
        k, _, rest = line.partition(':')
        if k in ('MemTotal', 'MemAvailable', 'SwapTotal', 'SwapFree'):
            info[k] = int(rest.split()[0]) * 1024
    total = info.get('MemTotal', 0)
    avail = info.get('MemAvailable', 0)
    used = max(0, total - avail)
    swap_total = info.get('SwapTotal', 0)
    swap_used = max(0, swap_total - info.get('SwapFree', 0))
    return {
        'total': total, 'used': used,
        'percent': round(used * 100.0 / total, 1) if total else None,
        'swap_total': swap_total, 'swap_used': swap_used,
    }


def _find_cgroup_dir():
    """cgroup v2 の自分のディレクトリ(systemdのサービスならそのサービス分)。"""
    try:
        for line in _read('/proc/self/cgroup').splitlines():
            if line.startswith('0::'):
                d = '/sys/fs/cgroup' + line[3:].strip()
                if os.path.exists(os.path.join(d, 'memory.current')):
                    return d
    except Exception:
        pass
    return ''


def _app_memory():
    """このアプリ(systemdのサービス)のメモリ。MemoryMax に対する割合を見るためのもの。
    ページキャッシュは足りなければ解放されるので、inactive_file を引いた「作業セット」で見る。"""
    global _cgroup_dir
    if _cgroup_dir is None:
        _cgroup_dir = _find_cgroup_dir()
    if not _cgroup_dir:
        return None
    try:
        current = int(_read(os.path.join(_cgroup_dir, 'memory.current')))
        inactive_file = 0
        for line in _read(os.path.join(_cgroup_dir, 'memory.stat')).splitlines():
            if line.startswith('inactive_file '):
                inactive_file = int(line.split()[1])
                break
        working = max(0, current - inactive_file)
        raw = _read(os.path.join(_cgroup_dir, 'memory.max')).strip()
        limit = None if raw == 'max' else int(raw)
        return {
            'used': working, 'limit': limit,
            'percent': round(working * 100.0 / limit, 1) if limit else None,
        }
    except Exception:
        return None


def _process_rss():
    try:
        pages = int(_read('/proc/self/statm').split()[1])
        return pages * os.sysconf('SC_PAGE_SIZE')
    except Exception:
        return None


# ---------------------------------------------------------------- ストレージ
def _disk():
    try:
        du = shutil.disk_usage(DISK_PATH)
        return {'path': DISK_PATH, 'total': du.total, 'used': du.used, 'free': du.free,
                'percent': round(du.used * 100.0 / du.total, 1) if du.total else None}
    except Exception:
        return None


# ---------------------------------------------------------------- 温度
def _temperature():
    """取れれば最も高いセンサーの値(℃)。VPSなど、センサーが無い環境では None。"""
    global _temp_paths
    if _temp_paths is None:
        _temp_paths = (glob.glob('/sys/class/thermal/thermal_zone*/temp')
                       + glob.glob('/sys/class/hwmon/hwmon*/temp*_input'))
    best = None
    for p in _temp_paths:
        try:
            c = int(_read(p).strip()) / 1000.0
        except Exception:
            continue
        if 1.0 <= c <= 130.0 and (best is None or c > best):
            best = c
    return round(best, 1) if best is not None else None


# ---------------------------------------------------------------- まとめ
def _uptime():
    try:
        return int(float(_read('/proc/uptime').split()[0]))
    except Exception:
        return None


async def _collect_now():
    cpu, steal = await _cpu_percent()
    try:
        load = [round(x, 2) for x in os.getloadavg()]
    except Exception:
        load = None
    return {
        'cpu': {'percent': cpu, 'steal': steal, 'cores': os.cpu_count() or 1, 'load': load},
        'memory': _meminfo(),
        'app_memory': _app_memory(),
        'app_rss': _process_rss(),
        'disk': _disk(),
        'temp_c': _temperature(),
        'uptime': _uptime(),
        'timestamp': time.time(),
    }


async def collect():
    """CACHE_SECONDS 以内ならキャッシュを返す。同時に呼ばれても取得は1回だけ。"""
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    if _cache['data'] is not None and time.monotonic() - _cache['t'] < CACHE_SECONDS:
        return _cache['data']
    async with _lock:
        if _cache['data'] is not None and time.monotonic() - _cache['t'] < CACHE_SECONDS:
            return _cache['data']
        data = await _collect_now()
        _cache['data'] = data
        _cache['t'] = time.monotonic()
        return data
