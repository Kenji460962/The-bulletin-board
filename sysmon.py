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


# ================================================================ 詳細情報(管理者専用)
# ホスト名・IPアドレス・開いているポートなどを含むので、呼び出し側で必ず管理者に限定すること。
# 秘密情報が混ざりやすいもの(プロセスの引数・環境変数・ログ)は読まない。
# root でしか読めない値は、読めなければ項目を出さないだけにする。
# 外部コマンドは systemctl の一覧表示だけ(引数は固定)。
import platform
import pwd
import socket
import struct
import subprocess
import sys

try:
    import fcntl
except ImportError:               # Linux以外
    fcntl = None

_detail = {'t': 0.0, 'data': None}
_detail_lock = None
_rate_prev = None


def _s(path, default=''):
    try:
        return _read(path).strip()
    except Exception:
        return default


def _size(n):
    n = float(n)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024:
            return f'{n:.0f} {unit}' if unit in ('B', 'KB') else f'{n:.1f} {unit}'
        n /= 1024
    return f'{n:.2f} TB'


def _kv(title, pairs):
    return {'title': title, 'kv': [[k, str(v)] for k, v in pairs if v not in (None, '')]}


def _table(title, cols, rows):
    return {'title': title, 'cols': cols, 'rows': [[str(c) for c in r] for r in rows]}


# ---- 2回の測定の差から速度を出すもの
def _sample():
    cpu = {}
    other = {}
    for line in _read('/proc/stat').splitlines():
        p = line.split()
        if p[0].startswith('cpu') and p[0] != 'cpu':
            v = [int(x) for x in p[1:9]]
            cpu[int(p[0][3:])] = (sum(v), v[3] + v[4])
        elif p[0] in ('ctxt', 'intr', 'processes', 'procs_running', 'procs_blocked'):
            other[p[0]] = int(p[1])
    disk = {}
    for line in _s('/proc/diskstats').splitlines():
        p = line.split()
        # 読み込み回数, 読み込みセクタ, 書き込み回数, 書き込みセクタ, I/O時間(ms)
        disk[p[2]] = (int(p[3]), int(p[5]), int(p[7]), int(p[9]), int(p[12]))
    net = {}
    for line in _s('/proc/net/dev').splitlines()[2:]:
        name, _, rest = line.partition(':')
        v = [int(x) for x in rest.split()]
        net[name.strip()] = v
    proc = {}
    for d in os.listdir('/proc'):
        if not d.isdigit():
            continue
        try:
            raw = _read(f'/proc/{d}/stat')
            name = raw[raw.index('(') + 1:raw.rindex(')')]
            f = raw[raw.rindex(')') + 2:].split()
            proc[int(d)] = {'name': name, 'state': f[0], 'ticks': int(f[11]) + int(f[12]),
                            'threads': int(f[17]), 'start': int(f[19]),
                            'rss': int(f[21]) * os.sysconf('SC_PAGE_SIZE')}
        except Exception:
            continue
    return {'t': time.monotonic(), 'cpu': cpu, 'other': other, 'disk': disk, 'net': net, 'proc': proc}


def _user_of(pid):
    try:
        uid = os.stat(f'/proc/{pid}').st_uid
        return pwd.getpwuid(uid).pw_name
    except Exception:
        return '-'


def _system_section():
    osr = dict(l.split('=', 1) for l in _s('/etc/os-release').splitlines() if '=' in l)
    dmi = '/sys/class/dmi/id/'
    up = _uptime()
    return _kv('システム', [
        ('ホスト名', socket.gethostname()),
        ('OS', osr.get('PRETTY_NAME', '').strip('"')),
        ('カーネル', platform.release()),
        ('アーキテクチャ', platform.machine()),
        ('起動した日時', time.strftime('%Y-%m-%d %H:%M', time.localtime(time.time() - up)) if up else ''),
        ('タイムゾーン', time.strftime('%Z (UTC%z)')),
        ('本体', ' '.join(filter(None, [_s(dmi + 'sys_vendor'), _s(dmi + 'product_name')]))),
        ('マザーボード', ' '.join(filter(None, [_s(dmi + 'board_vendor'), _s(dmi + 'board_name')]))),
        ('BIOS', ' '.join(filter(None, [_s(dmi + 'bios_vendor'), _s(dmi + 'bios_version'), _s(dmi + 'bios_date')]))),
        ('再起動が必要な更新', 'あり' if os.path.exists('/var/run/reboot-required') else 'なし'),
    ])


def _cpu_sections(a, b, dt):
    info = _s('/proc/cpuinfo')
    model = next((l.split(':', 1)[1].strip() for l in info.splitlines() if l.startswith('model name')), '')
    base = '/sys/devices/system/cpu/cpu0/cpufreq/'

    def mhz(path):
        v = _s(path)
        return f'{int(v) / 1000:.0f} MHz' if v.isdigit() else ''

    def rate(key):
        return f"{(b['other'].get(key, 0) - a['other'].get(key, 0)) / dt:,.0f} 回/秒"

    summary = _kv('CPU', [
        ('型番', model),
        ('論理コア数', os.cpu_count()),
        ('周波数の範囲', ' 〜 '.join(filter(None, [mhz(base + 'cpuinfo_min_freq'), mhz(base + 'cpuinfo_max_freq')]))),
        ('ガバナー', _s(base + 'scaling_governor')),
        ('熱による速度制限の回数', _s('/sys/devices/system/cpu/cpu0/thermal_throttle/core_throttle_count')),
        ('コンテキストスイッチ', rate('ctxt')),
        ('割り込み', rate('intr')),
        ('新しいプロセス', rate('processes')),
        ('実行中 / I/O待ち', f"{b['other'].get('procs_running', 0)} / {b['other'].get('procs_blocked', 0)}"),
    ])
    rows = []
    for i in sorted(b['cpu']):
        total = b['cpu'][i][0] - a['cpu'].get(i, b['cpu'][i])[0]
        idle = b['cpu'][i][1] - a['cpu'].get(i, b['cpu'][i])[1]
        use = f'{100 * (1 - idle / total):.1f}%' if total > 0 else '-'
        rows.append([f'CPU{i}', use, mhz(f'/sys/devices/system/cpu/cpu{i}/cpufreq/scaling_cur_freq') or '-'])
    return [summary, _table('コアごとの状態', ['コア', '使用率', '現在の周波数'], rows)]


def _sensor_section():
    kinds = [('temp', '温度', 1000, '℃', 1), ('fan', 'ファン', 1, 'RPM', 0), ('in', '電圧', 1000, 'V', 3),
             ('power', '電力', 1000000, 'W', 1), ('curr', '電流', 1000, 'A', 2)]
    rows = []
    for hw in sorted(glob.glob('/sys/class/hwmon/hwmon*')):
        chip = _s(hw + '/name') or os.path.basename(hw)
        for prefix, label, div, unit, digits in kinds:
            for p in sorted(glob.glob(f'{hw}/{prefix}[0-9]*_input')):
                raw = _s(p)
                try:
                    value = int(raw) / div
                except ValueError:
                    continue
                name = _s(p.replace('_input', '_label')) or os.path.basename(p).replace('_input', '')
                rows.append([chip, label, name, f'{value:.{digits}f} {unit}'])
    return _table('センサー', ['チップ', '種類', '名前', '値'], rows)


def _memory_section():
    names = [('MemTotal', '合計'), ('MemAvailable', '利用可能'), ('MemFree', '未使用'), ('Buffers', 'バッファ'),
             ('Cached', 'ページキャッシュ'), ('Shmem', '共有メモリ'), ('AnonPages', 'プロセスの匿名ページ'),
             ('Slab', 'カーネルのSlab'), ('PageTables', 'ページテーブル'), ('Dirty', '書き込み待ち'),
             ('Writeback', '書き込み中'), ('Committed_AS', '確保を約束した量'),
             ('SwapTotal', 'スワップ合計'), ('SwapFree', 'スワップ空き')]
    info = {}
    for line in _s('/proc/meminfo').splitlines():
        k, _, rest = line.partition(':')
        info[k] = int(rest.split()[0]) * 1024
    pairs = [(label, _size(info[k])) for k, label in names if k in info]
    oom = next((l.split()[1] for l in _s('/proc/vmstat').splitlines() if l.startswith('oom_kill ')), '')
    pairs.append(('メモリ不足で強制終了した回数', oom))
    for line in _s('/proc/swaps').splitlines()[1:]:
        p = line.split()
        pairs.append((f'スワップ先 {p[0]}', f'{_size(int(p[3]) * 1024)} / {_size(int(p[2]) * 1024)}'))
    return _kv('メモリの内訳', pairs)


def _disk_sections(a, b, dt):
    devs = []
    for d in sorted(glob.glob('/sys/block/*')):
        name = os.path.basename(d)
        if name.startswith(('loop', 'ram', 'zram', 'dm-', 'sr', 'fd')):
            continue
        new = b['disk'].get(name)
        old = a['disk'].get(name, new)
        kind = 'NVMe' if name.startswith('nvme') else ('HDD' if _s(d + '/queue/rotational') == '1' else 'SSD')
        row = [name, _s(d + '/device/model') or '-', kind, _size(int(_s(d + '/size', '0') or 0) * 512)]
        if new:
            row += [_size((new[1] - old[1]) * 512 / dt) + '/秒', _size((new[3] - old[3]) * 512 / dt) + '/秒',
                    f'{((new[0] - old[0]) + (new[2] - old[2])) / dt:.0f}',
                    f'{min(100.0, (new[4] - old[4]) / (dt * 10)):.0f}%',
                    _size(new[1] * 512), _size(new[3] * 512)]
        else:
            row += ['-'] * 6
        devs.append(row)

    skip = {'squashfs', 'tmpfs', 'devtmpfs', 'overlay', 'nsfs', 'ramfs'}
    mounts, seen = [], set()
    for line in _s('/proc/mounts').splitlines():
        src, point, fstype, opts = line.split()[:4]
        if not src.startswith('/dev/') or fstype in skip or src in seen:
            continue
        seen.add(src)
        point = point.replace('\\040', ' ')
        try:
            st = os.statvfs(point)
        except OSError:
            continue
        total = st.f_blocks * st.f_frsize
        used = total - st.f_bfree * st.f_frsize
        inode = f'{100 * (st.f_files - st.f_ffree) / st.f_files:.1f}%' if st.f_files else '-'
        avail = st.f_bavail * st.f_frsize
        pct = f'{100 * used / (used + avail):.1f}%' if used + avail else '-'
        mounts.append([point, src, fstype, pct, _size(used), _size(avail), _size(total),
                       inode, '読み取り専用' if 'ro' in opts.split(',') else '読み書き'])
    return [
        _table('ディスク', ['名前', '型番', '種類', '容量', '読み込み', '書き込み', 'IOPS', '稼働率',
                          '起動後の読込', '起動後の書込'], devs),
        _table('マウント先', ['場所', 'デバイス', '形式', '使用率', '使用', '空き', '容量', 'inode', '状態'], mounts),
    ]


def _ipv4(name):
    if fcntl is None:
        return ''
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            res = fcntl.ioctl(s.fileno(), 0x8915, struct.pack('256s', name[:15].encode()))
        return socket.inet_ntoa(res[20:24])
    except OSError:
        return ''


def _network_sections(a, b, dt):
    v6 = {}
    for line in _s('/proc/net/if_inet6').splitlines():
        p = line.split()
        v6.setdefault(p[5], []).append(socket.inet_ntop(socket.AF_INET6, bytes.fromhex(p[0])))
    rows = []
    for name, new in sorted(b['net'].items()):
        old = a['net'].get(name, new)
        base = f'/sys/class/net/{name}/'
        speed = _s(base + 'speed')
        rows.append([
            name, _s(base + 'operstate'), ' '.join(filter(None, [_ipv4(name)] + v6.get(name, []))) or '-',
            _s(base + 'address') or '-', f'{speed} Mbps' if speed.isdigit() else '-', _s(base + 'mtu'),
            _size((new[0] - old[0]) / dt) + '/秒', _size((new[8] - old[8]) / dt) + '/秒',
            _size(new[0]), _size(new[8]), f'{new[2] + new[10]} / {new[3] + new[11]}',
        ])

    states = {'01': 'ESTABLISHED', '02': 'SYN_SENT', '03': 'SYN_RECV', '04': 'FIN_WAIT1', '05': 'FIN_WAIT2',
              '06': 'TIME_WAIT', '07': 'CLOSE', '08': 'CLOSE_WAIT', '09': 'LAST_ACK', '0A': 'LISTEN', '0B': 'CLOSING'}
    counts, listen = {}, set()
    for proto in ('tcp', 'tcp6', 'udp', 'udp6'):
        for line in _s('/proc/net/' + proto).splitlines()[1:]:
            p = line.split()
            addr, port = p[1].split(':')
            if proto.startswith('tcp'):
                counts[p[3]] = counts.get(p[3], 0) + 1
                if p[3] != '0A':
                    continue
            elif int(p[2].split(':')[1], 16) != 0:
                continue
            raw = b''.join(bytes.fromhex(addr[i:i + 8])[::-1] for i in range(0, len(addr), 8))
            ip = socket.inet_ntop(socket.AF_INET if len(raw) == 4 else socket.AF_INET6, raw)
            local = ip.startswith('127.') or ip == '::1' or ip.startswith('::ffff:127.')
            listen.add((int(port, 16), proto, ip, 'このサーバー内だけ' if local else '外から届く可能性あり'))

    routes = []
    for line in _s('/proc/net/route').splitlines()[1:]:
        p = line.split()
        if p[1] == '00000000':
            routes.append(('デフォルトゲートウェイ', f"{socket.inet_ntoa(struct.pack('<I', int(p[2], 16)))}({p[0]})"))
    dns = [l.split()[1] for l in _s('/etc/resolv.conf').splitlines() if l.startswith('nameserver ')]
    conns = routes + [('DNS', ', '.join(dns))] + [(states.get(k, k), v) for k, v in sorted(counts.items())]
    return [
        _table('ネットワーク', ['名前', '状態', 'IPアドレス', 'MAC', 'リンク速度', 'MTU', '受信', '送信',
                              '起動後の受信', '起動後の送信', 'エラー / 破棄'], rows),
        _kv('接続の状況', conns),
        _table('待ち受けているポート', ['ポート', '方式', 'アドレス', '範囲'], sorted(listen)),
    ]


def _process_sections(a, b, dt):
    hz = os.sysconf('SC_CLK_TCK')
    up = _uptime() or 0
    items, states, threads = [], {}, 0
    for pid, p in b['proc'].items():
        old = a['proc'].get(pid)
        cpu = 100.0 * (p['ticks'] - old['ticks']) / hz / dt if old and old['start'] == p['start'] else 0.0
        items.append((pid, p, cpu))
        states[p['state']] = states.get(p['state'], 0) + 1
        threads += p['threads']

    def rows(key):
        out = []
        for pid, p, cpu in sorted(items, key=key, reverse=True)[:15]:
            age = max(0, int(up - p['start'] / hz))
            out.append([pid, p['name'], _user_of(pid), f'{cpu:.1f}%', _size(p['rss']), p['threads'],
                        f'{age // 86400}日{age % 86400 // 3600}時間{age % 3600 // 60}分'])
        return out

    cols = ['PID', '名前', 'ユーザー', 'CPU(1コア=100%)', 'メモリ', 'スレッド', '稼働時間']
    try:
        fds = len(os.listdir('/proc/self/fd'))
    except OSError:
        fds = ''
    limit = next((l.split()[3] for l in _s('/proc/self/limits').splitlines() if l.startswith('Max open files')), '')
    me = b['proc'].get(os.getpid(), {})
    return [
        _kv('プロセス全体', [('プロセス数', len(items)), ('スレッド数', threads),
                             ('ゾンビ', states.get('Z', 0)), ('I/O待ちで停止中', states.get('D', 0))]),
        _table('CPUを使っているプロセス', cols, rows(lambda x: x[2])),
        _table('メモリを使っているプロセス', cols, rows(lambda x: x[1]['rss'])),
        _kv('このアプリ(応答したworker)', [
            ('PID', os.getpid()), ('Python', sys.version.split()[0]), ('スレッド数', me.get('threads')),
            ('開いているファイル', f'{fds} / {limit}'), ('実メモリ', _size(me.get('rss', 0)))]),
    ]


def _service_section():
    try:
        out = subprocess.run(
            ['systemctl', 'list-units', '--type=service', '--state=running,failed',
             '--no-legend', '--plain', '--no-pager'],
            capture_output=True, text=True, timeout=4, check=True).stdout
    except Exception:
        return _kv('サービス', [('状態', '取得できません')])
    rows = []
    for line in out.splitlines():
        p = line.split(None, 4)
        if len(p) >= 4:
            rows.append([p[0], '失敗' if p[2] == 'failed' else '稼働中', p[4] if len(p) > 4 else ''])
    rows.sort(key=lambda r: (r[1] != '失敗', r[0]))
    return _table('サービス', ['名前', '状態', '説明'], rows)


def _usb_section():
    rows = []
    for d in sorted(glob.glob('/sys/bus/usb/devices/*')):
        product = _s(d + '/product')
        if product:
            rows.append([os.path.basename(d), _s(d + '/manufacturer') or '-', product,
                         f"{_s(d + '/idVendor')}:{_s(d + '/idProduct')}"])
    return _table('USB機器', ['位置', 'メーカー', '製品名', 'ID'], rows)


def _collect_detail_now():
    """別スレッドで動かす(ファイルを多く読むため、イベントループを止めない)。"""
    global _rate_prev
    prev = _rate_prev
    if prev is None or time.monotonic() - prev['t'] > 60:
        prev = _sample()
        time.sleep(0.5)
    cur = _sample()
    _rate_prev = cur
    dt = max(0.001, cur['t'] - prev['t'])
    parts = [
        lambda: _system_section(),
        lambda: _cpu_sections(prev, cur, dt),
        lambda: _sensor_section(),
        lambda: _memory_section(),
        lambda: _disk_sections(prev, cur, dt),
        lambda: _network_sections(prev, cur, dt),
        lambda: _process_sections(prev, cur, dt),
        lambda: _service_section(),
        lambda: _usb_section(),
    ]
    sections = []
    for part in parts:
        try:
            r = part()
            sections.extend(r if isinstance(r, list) else [r])
        except Exception as e:     # 1項目の失敗で全体を落とさない
            print(f'[sysmon] 詳細の取得に失敗: {e!r}')
    return sections


async def collect_detail():
    global _detail_lock
    if _detail_lock is None:
        _detail_lock = asyncio.Lock()
    async with _detail_lock:
        if _detail['data'] is None or time.monotonic() - _detail['t'] >= CACHE_SECONDS:
            _detail['data'] = await asyncio.to_thread(_collect_detail_now)
            _detail['t'] = time.monotonic()
        return _detail['data']


# ================================================================ ストレージ使用量の推移
# 1時間に1回、マウント先ごとの使用量を JSON ファイルに追記する。
# 直近14日は1時間ごと、それより前は1日1件に間引き、2年分まで残す(ファイルは数百KB程度)。
import json

HISTORY_PATH = os.environ.get('SYSMON_HISTORY_PATH') or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'storage_history.json')
HISTORY_INTERVAL = 3600
_HOURLY_KEEP = 14 * 86400
_DAILY_KEEP = 730 * 86400


def _usage_by_mount():
    out, seen = {}, set()
    for line in _read('/proc/mounts').splitlines():
        src, point, fstype = line.split()[:3]
        if not src.startswith('/dev/') or fstype == 'squashfs' or src in seen:
            continue
        seen.add(src)
        point = point.replace('\\040', ' ')
        try:
            st = os.statvfs(point)
        except OSError:
            continue
        used = (st.f_blocks - st.f_bfree) * st.f_frsize
        out[point] = [used, st.f_bavail * st.f_frsize]     # [使用, 空き]
    return out


def read_storage_history():
    """[{'t': UNIX秒, 'm': {マウント先: [使用, 空き]}}, ...](古い順)"""
    try:
        with open(HISTORY_PATH, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except FileNotFoundError:
        return []
    except ValueError:
        # 壊れていたら退避して作り直す(上書きで消さない)
        os.replace(HISTORY_PATH, HISTORY_PATH + '.broken')
        return []


def record_storage():
    now = int(time.time())
    data = read_storage_history()
    if data and now - data[-1]['t'] < HISTORY_INTERVAL - 120:   # 複数workerでも二重に書かない
        return
    data.append({'t': now, 'm': _usage_by_mount()})
    kept, days = [], set()
    for r in reversed(data):
        age = now - r['t']
        if age > _DAILY_KEEP:
            continue
        if age > _HOURLY_KEEP:
            day = time.strftime('%Y-%m-%d', time.localtime(r['t']))
            if day in days:
                continue
            days.add(day)
        kept.append(r)
    kept.reverse()
    tmp = f'{HISTORY_PATH}.{os.getpid()}.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(kept, f, separators=(',', ':'))
    os.replace(tmp, HISTORY_PATH)


async def storage_history_loop():
    while True:
        try:
            await asyncio.to_thread(record_storage)
        except Exception as e:
            print(f'[sysmon] ストレージの記録に失敗: {e!r}')
        await asyncio.sleep(600)    # 記録の間隔は record_storage 側で1時間に制限している
