"""書き込みの「行動と中身」を見て、田代砲・AIの連投を抑える(security_guard.py の次の層)。

security_guard.py は「リクエストの量・大きさ」を見る層。こちらは「書き込みの中身と振る舞い」を見る層。
IPは「1人」として数えない(Webプロキシ・学校・モバイル回線では、1つのIPを大勢が共有するため)。

■ 考え方: いきなり止めない。段階を踏んで、普通の人には気づかれないようにする
  0. 通常          … 何も起きない。
  1. 待ってもらう  … 短時間に多すぎる/同じ内容の連投 → その端末だけ「あと◯秒」(429)。
  2. 1回だけ確認   … ボットらしい動き・攻撃中の新規端末 → Cloudflare Turnstileを1回通せば30分は免除。
                      Turnstile未設定なら「ゆっくりなら書ける」スローレーン(20秒に1回)に落とすだけで、締め出さない。
  3. 一時ミュート  … 確認を通らず悪質な行動を繰り返す端末だけ10分。BANはしない(BANは既存機能の役割)。

■ 見ているもの
  ・端末ごとの投稿ペース(cookie 2本 user_bbs_token / bbs_dev の両方を別々に数える)
  ・同じ内容/ほぼ同じ内容の繰り返し(記号・数字・URLだけ変えるコピペ対策)
  ・複数の端末から同じ文面が一斉に来る「一斉コピペ」(田代砲の典型)。短い文面(「草」など)は対象外
  ・投稿間隔が機械的に一定(AIや自動化ツールの連投)
  ・サイト全体の投稿量が危険な水準(30秒に45件超)になったら「攻撃モード」。このとき確認を求められるのは「常連でない端末」だけ。常連・会員は影響なし
  ・同じIPから使い捨てcookieで大量の新規端末が投稿してくる(cookie作り直し対策)。確認済みの端末は巻き込まない
  ・ハニーポット欄(人間には見えない欄に入力がある)、ページ表示から1秒未満での送信
  ・悪質な端末(意味不明な文字列・ミュート・バン)が出たIPは30分「要注意」。IDを作り直して戻ってきても、そのIPの常連でない端末は同じ枠(IP全体で共有)で絞る
  ・入力速度(文字数 ÷ 前の投稿またはページ表示からの経過時間)が人間にはありえない速さ。常連でない端末だけ対象
  ・WebSocketの同時接続数(端末ごと・IPごと)

app.py からの使い方は同梱の PATCH_NOTES.md を参照。
"""
import asyncio
import hashlib
import hmac
import html
import math
import os
import re
import time
import unicodedata
import zlib
from collections import deque, namedtuple

import httpx

import security_guard

# =========================================================
# 設定値(まずはこのまま。運用しながら調整する)
# =========================================================
TURNSTILE_SECRET = os.environ.get('TURNSTILE_SECRET', '')
TURNSTILE_SITEKEY = os.environ.get('TURNSTILE_SITEKEY', '')
_fs = os.environ.get('FLOOD_GUARD_SECRET') or os.environ.get('FLASK_SECRET_KEY')
if not _fs or _fs in ('change-me', 'super_secret_bbs_key_12345'):
    import secrets as _secrets
    _fs = _secrets.token_urlsafe(48)       # 弱い/未設定の鍵は使わない(再起動でフォームトークンが無効になるだけ)
    print('[flood_guard] FLOOD_GUARD_SECRET / FLASK_SECRET_KEY が未設定のため、起動ごとのランダム鍵を使います')
FORM_SECRET = _fs.encode()

# --- 投稿ペース(端末ごと) ---
REPLY_MIN_INTERVAL = 2.0                    # 同じ端末の連続投稿の最短間隔(秒)。従来の「IPごと3秒」を端末ごとに置き換え
REPLY_LIMITS = ((60.0, 12), (600.0, 60))    # (窓の秒数, 上限回数): 1分12回・10分60回
ANON_LIMITS = ((60.0, 8), (600.0, 30))      # cookieなし(IP単位の匿名枠)。cookieは最初のアクセスで配られるので、持たない投稿は自動化の疑い
# --- 同じ内容の繰り返し ---
DUP_WINDOW, DUP_PER_ID, DUP_WAIT = 600.0, 3, 60     # 10分に同じ内容が3回目 → 60秒待ち
SIMILAR_THRESHOLD = 0.85                             # 文字2-gramの類似度。これ以上は「ほぼ同じ」
MIN_NORM_LEN = 4                                     # 正規化後これ未満(「草」「うん」等)は内容チェックの対象外
# --- 一斉コピペ(複数端末から同じ文面) ---
CAMPAIGN_WINDOW, CAMPAIGN_IDS, CAMPAIGN_BLOCK, CAMPAIGN_MIN_LEN = 300.0, 4, 600.0, 6
# --- 機械的な間隔 ---
ROBOTIC_POSTS, ROBOTIC_MAX_MEAN, ROBOTIC_MAX_CV = 8, 25.0, 0.12   # 直近8投稿、平均25秒未満、ばらつき(変動係数)12%未満
# --- 攻撃モード(サイト全体) ---
ATTACK_POSTS_30S = 45                      # サイト全体で30秒に45投稿(=1.5件/秒)を超えたら。サーバー負荷そのものを見る。
                                           # 「新規ユーザーが急に増えた」だけでは発動しない(バズ・再起動直後・学校の一斉アクセスを攻撃扱いしないため)
ATTACK_SECONDS = 300
TRUST_MIN_POSTS, TRUST_MIN_AGE = 5, 600.0  # 5投稿以上かつ10分以上前から見ている端末 / ログイン会員は「常連」
# --- 使い捨てcookie ---
CHURN_IDS, CHURN_WINDOW, CHURN_RATIO, CHURN_RATE_60S = 30, 600.0, 0.5, 20   # 同じIPから10分に30台以上の「未確認の端末」が投稿し、かつ投稿の半数以上が「その端末の初投稿」
                                                        # さらに、その未確認端末の投稿が同じIPから1分に60件以上(=1秒に1件)。
                                                        # (cookieを毎回作り直す荒らしは投稿のほぼ全部が初投稿で速い。共有IPの普通の人たちは1人が何回も書く・ゆっくり書くので当たらない。
                                                        #  再起動直後や学校の一斉アクセスで「全員が初めて」に見えても、速度が足りないので当たらない)
# --- 意味のない文字列(記号まじりのランダム文字列)の連投 ---
GIB_MIN_RUN = 60                           # 空白なしのASCII列がこの長さ以上のときだけ判定(コード片・短い顔文字を巻き込まない)
GIB_SYMBOL_RATIO, GIB_SWITCH_RATIO, GIB_MIN_DISTINCT = 0.20, 0.60, 25   # 記号の割合 / 文字種の切り替わり率 / 異なる文字の数
RAND_MIN_LEN, RAND_DISTINCT_RATIO, RAND_MAX_KANA = 120, 0.70, 0.50   # 「ほぼ全部が違う文字」(ハングル・漢字・仮名まじりのランダム列)。普通の日本語は120文字で0.6未満。仮名が半分以上の文章は対象外
LOOP_MIN_LEN, LOOP_UNIT_MIN, LOOP_UNIT_MAX, LOOP_COVER, LOOP_MIN_DISTINCT = 80, 4, 80, 0.60, 4   # 同じ塊を5回以上くり返す列(ひらがなの塊を何十回も貼る手口)。文面の6割以上がくり返しで、塊に4種類以上の文字があるとき対象
GIB_SHORT_RUN, GIB_SHORT_SYMBOL_RATIO, GIB_SHORT_SWITCH_RATIO, GIB_SHORT_MIN_DISTINCT = 30, 0.25, 0.70, 20
                                           # 第2段階: 30〜59文字の短めのランダム列。短い分、判定は厳しめ(記号25%以上・切り替わり70%以上)
NEW_DEVICE_LIMITS = ((60.0, 8), (600.0, 30))   # 「常連でも確認済みでもない端末」の投稿枠(1分8回・10分30回)。cookieなしの匿名枠と同じ。内容に関係なく連投を絞る
LOREM_MIN_WORDS, LOREM_RATIO = 8, 0.60    # Lorem ipsum(ダミーのラテン語文)をシャッフルして貼るBot: 英単語が8語以上あり、その6割以上がLorem ipsumの語彙なら対象
TYPING_MIN_CHARS, TYPING_MAX_CPS = 80, 15    # 入力速度チェック: 空白を除いて80文字以上の投稿が、毎秒15文字を超える速さで来たら「人間では無理」とみなす(例: 200文字を3秒後に投稿=毎秒66文字)
MOJI_CHARS, MOJI_MIN_COUNT, MOJI_RATIO = '縺繧繝縲', 8, 0.05    # 文字化け(UTF-8をShift_JISで読んだ「縺ｧ縺ｨ…」)。「縺」「繧」「繝」「縲」は普通の文章にほぼ出ない。8個以上かつ5%以上で対象
PERIOD_MIN_LEN, PERIOD_REPEATS = 100, 2.5    # 全体が同じ塊の周期的なくり返し(塊の長さは問わない)。100文字以上で、2.5周以上くり返していれば対象
HOT_IP_SECONDS = 1800.0                  # 悪質な端末が出たIPを「要注意」にしておく時間(30分)。その間、このIPの常連でない端末は確認(またはスローレーン)の対象。常連・会員・確認済みは影響なし
GIB_STRIKE_WEIGHT = 3                      # 1回で違反3回分(すぐ「確認」の対象になる)
GIB_ATTACK_COUNT, GIB_ATTACK_WINDOW = 5, 60.0   # サイト全体で1分に5回見つかったら、攻撃モードに入る(新規端末にTurnstile)
# --- 違反の積み上げ ---
STRIKE_WINDOW = 600.0
STRIKES_FOR_CHALLENGE, STRIKES_FOR_MUTE, MUTE_SECONDS = 3, 8, 600
# --- Turnstile ---
VERIFY_TTL = 1800.0                        # 一度確認を通ったら30分は免除
VERIFY_CALLS_PER_MIN = 8                   # 確認APIを叩く回数の上限(端末ごと)。確認機能を踏み台にされないため
FALLBACK_WAIT = 20                         # Turnstile未設定時のスローレーン: 端末は20秒に1回
FALLBACK_IP_POSTS = 6                      #   ・同じIPの未確認端末は、全員合わせて20秒に6回(攻撃/使い捨てcookieのときだけ)
FALLBACK_GLOBAL_POSTS = 15                 #   ・攻撃モード中の未確認端末は、サイト全体で10秒に15回
# --- 新規登録 ---
REGISTER_MIN_FILL = 2.0                    # 登録フォームを開いてからこの秒数未満の送信は自動化とみなす(パスワードマネージャーの自動入力を考えて短め)
# --- ハニーポット/フォームトークン ---
FORM_MIN_FILL = 1.0                        # ページ表示からこの秒数未満の送信は自動化とみなす
FORM_TOKEN_TTL = 6 * 3600
# --- WebSocket ---
WS_PER_TOKEN, WS_PER_IP, WS_PER_ANON_IP, WS_TOTAL = 8, 150, 30, 500   # WS_TOTAL: 1500→500(512MB環境で収まる本数。DM用は app.py の DM_WS_TOTAL_MAX で別管理)
TRACK_MAX_KEYS = 30000                    # 各表の件数の上限(メモリ保護)

Decision = namedtuple('Decision', 'action wait reason message')   # action: ok / wait / challenge / reject
_OK = Decision('ok', 0, '', '')


def _now() -> float:           # テストで差し替えられるように分けてある
    return time.monotonic()


# =========================================================
# 状態(すべてメモリ上。再起動すると「全員が初めて」に戻る点に注意 → 攻撃モードの誤爆を防ぐため判定は急増ベース)
# =========================================================
_posts = {}          # key -> deque[時刻]
_hist = {}           # key -> deque[(時刻, 正規化hash, 2-gram集合)]
_strikes = {}        # key -> deque[時刻]
_muted = {}          # key -> 解除時刻
_verified = {}       # key -> 免除の期限
_verify_calls = {}   # key -> deque[時刻]
_seen = {}           # key -> [初めて見た時刻, 成功投稿数]
_campaign = {}       # 正規化hash -> deque[(時刻, key)]
_campaign_block = {} # 正規化hash -> 解除時刻
_ip_ids = {}         # ipk -> deque[(時刻, key)]  未確認の新規端末の投稿
_site_posts = deque()
_gib_site = deque()  # 意味のない文字列が見つかった時刻(サイト全体)
_lane_ip = {}         # ipk -> deque[時刻]  スローレーン(Turnstile未設定時)のIP単位の枠
_lane_global = deque()  # 攻撃モード中の「未確認端末」全体の枠
_hot_ip = {}         # ipk -> 要注意の解除時刻(悪質な端末が出たIP。cookie/IDを作り直されても追えるように)
_attack_until = 0.0
_ws_count = {}
_ws_total = 0
_last_prune = 0.0


# =========================================================
# 補助
# =========================================================
def _slide(dq, now, window):
    while dq and now - dq[0] > window:
        dq.popleft()


def _slide_t(dq, now, window):          # (時刻, ...) のタプルを持つdeque用
    while dq and now - dq[0][0] > window:
        dq.popleft()


def _keys(ip, token, dev):
    """端末を表すキー。cookie 2本を別々に数える(片方を作り直しても、残る1本で積み上がる)。"""
    ks = []
    if security_guard.valid_token(token):
        ks.append(('t', token))
    if security_guard.valid_token(dev):
        ks.append(('d', dev))
    ipk = security_guard.ip_key(ip) if ip else 'unknown'
    if not ks:
        return [('a', ipk)], ipk, True       # cookieなし/偽造 = IP単位の匿名枠
    return ks, ipk, False


def _norm(text: str) -> str:
    t = unicodedata.normalize('NFKC', html.unescape(text or '')).lower()
    t = re.sub(r'>>\d+', '', t)                    # アンカーは無視
    t = re.sub(r'https?://\S+', 'u', t)            # URLは同一視
    t = re.sub(r'[\W\d_]+', '', t)                 # 空白・記号・数字・絵文字を除去(かな・漢字・英字は残る)
    t = re.sub(r'(.)\1{2,}', r'\1\1', t)           # 「wwwww」「草草草草」→ 短く
    return t[:300]


_MH_SEEDS = tuple(range(1, 17))


def _grams(t: str):
    """文面の「指紋」(2文字ずつの断片16個のminhash)。文字列全体を持たないので、1投稿あたり約0.5KBで済む。
    10文字未満は類似判定の対象外なので持たない。"""
    t = t[:120]
    if len(t) < 10:
        return None
    gs = [t[i:i + 2].encode() for i in range(len(t) - 1)]
    return tuple(min(zlib.crc32(g, sd) for g in gs) for sd in _MH_SEEDS)


def _jaccard(a, b) -> float:
    if not a or not b:
        return 0.0
    return sum(1 for x, y in zip(a, b) if x == y) / len(a)


def _mark_hot(ipk, now):
    _hot_ip[ipk] = now + HOT_IP_SECONDS


def report_ban(ip) -> None:
    """app.py のバン処理から呼ぶ。バンした書き込みのIPを「要注意」にする(IDを変えて戻ってきても、そのIPの新規端末は絞られる)。
    例: flood_guard.report_ban(banned_post_ip)。IPが分からなければ呼ばなくてよい。"""
    if not ip or ip in security_guard.TRUSTED_IPS:
        return
    _mark_hot(security_guard.ip_key(ip), _now())


def _strike(keys, now, weight=1):
    for k in keys:
        dq = _strikes.setdefault(k, deque())
        _slide(dq, now, STRIKE_WINDOW)
        for _ in range(weight):
            dq.append(now)


def _strike_count(keys, now) -> int:
    n = 0
    for k in keys:
        dq = _strikes.get(k)
        if dq:
            _slide(dq, now, STRIKE_WINDOW)
            n = max(n, len(dq))
    return n


def _is_verified(keys, now) -> bool:
    return any(_verified.get(k, 0) > now for k in keys)


def _is_trusted(keys, is_member, now) -> bool:
    if is_member:
        return True
    for k in keys:
        s = _seen.get(k)
        if s and s[1] >= TRUST_MIN_POSTS and now - s[0] >= TRUST_MIN_AGE:
            return True
    return False


def _pace_wait(keys, now, limits, min_interval):
    """戻り値: (待ち秒数, 窓の上限に当たったか)。最短間隔だけの待ちは違反として数えない(連打した人を罰しないため)。"""
    wait, hard = 0, False
    longest = max(w for w, _ in limits)
    for k in keys:
        dq = _posts.setdefault(k, deque())
        _slide(dq, now, longest)
        if dq and now - dq[-1] < min_interval:
            wait = max(wait, math.ceil(min_interval - (now - dq[-1])))
        for w, m in limits:
            recent = [t for t in dq if now - t <= w]
            if len(recent) >= m:
                wait = max(wait, math.ceil(w - (now - recent[0])))
                hard = True
    return wait, hard


def _is_robotic(keys, now) -> bool:
    for k in keys:
        dq = _posts.get(k)
        if not dq or len(dq) < ROBOTIC_POSTS:
            continue
        ts = list(dq)[-ROBOTIC_POSTS:]
        iv = [b - a for a, b in zip(ts, ts[1:])]
        mean = sum(iv) / len(iv)
        if mean <= 0 or mean >= ROBOTIC_MAX_MEAN:
            continue
        var = sum((x - mean) ** 2 for x in iv) / len(iv)
        if math.sqrt(var) / mean < ROBOTIC_MAX_CV:
            return True
    return False


_URL_RE = re.compile(r'https?://\S+')
_ASCII_RUN_RE = re.compile(r'[!-~]+')       # 空白なしのASCII印字文字の連なり(ひらがな・漢字・絵文字・空白で途切れる)


def _cls(c: str) -> int:
    if 'a' <= c <= 'z':
        return 1
    if 'A' <= c <= 'Z':
        return 2
    if '0' <= c <= '9':
        return 3
    return 4


def _is_ascii_noise(text: str) -> bool:
    """「fpWAI!]|[B#,W8a1R0S1o+5^Ww@R2...」のような、記号まじりのランダム文字列か。
    普通の文章(日本語・英語・URL・コード片・ハッシュ値・顔文字・ASCIIアート)には当たらないように、4つの条件が全部そろったときだけ True。
      ・空白なしのASCII列が GIB_MIN_RUN 文字以上
      ・記号の割合が高い(ハッシュやBase64は記号が少ないので当たらない)
      ・小文字/大文字/数字/記号の切り替わりが激しい(「!!!!!」「|_|_|」のような繰り返しは当たらない)
      ・使われている文字の種類が多い(コード片は種類が少ない)
    content は html.escape 済みで渡ってくるので、先に元に戻す。"""
    t = html.unescape(text or '')
    t = _URL_RE.sub(' ', t)
    t = re.sub(r'>>\d+', ' ', t)
    for run in _ASCII_RUN_RE.findall(t):
        if len(run) < GIB_SHORT_RUN:
            continue
        cl = [_cls(c) for c in run]
        symbols = sum(1 for c in cl if c == 4) / len(run)
        switches = sum(1 for a, b in zip(cl, cl[1:]) if a != b) / (len(run) - 1)
        distinct = len(set(run))
        if len(run) >= GIB_MIN_RUN:
            if symbols >= GIB_SYMBOL_RATIO and switches >= GIB_SWITCH_RATIO and distinct >= GIB_MIN_DISTINCT:
                return True
        elif symbols >= GIB_SHORT_SYMBOL_RATIO and switches >= GIB_SHORT_SWITCH_RATIO and distinct >= GIB_SHORT_MIN_DISTINCT:
            return True
    return False


def _is_random_script(text: str) -> bool:
    """ハングル・漢字などを、ほぼ全部ちがう文字でランダムに並べた文字列か(例: 뜯덕뭐탭큉…)。
    普通の文章は同じ文字(の・に・하・는 など)が何度も出るので、「文字の種類 ÷ 文字数」は低い。
    ランダム列はほぼ1に近い。さらに、日本語の文章には仮名が必ず混ざるので、仮名が多いものは対象外。"""
    t = _URL_RE.sub('', html.unescape(text or ''))
    t = re.sub(r'>>\d+', '', t)
    t = ''.join(t.split())[:300]
    if len(t) < RAND_MIN_LEN:
        return False
    kana = sum(1 for c in t if '\u3040' <= c <= '\u30ff')
    if kana / len(t) >= RAND_MAX_KANA:
        return False
    return len(set(t)) / len(t) >= RAND_DISTINCT_RATIO


_LOREM_WORDS = frozenset("""lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor incididunt ut labore et dolore magna
aliqua enim ad minim veniam quis nostrud exercitation ullamco laboris nisi aliquip ex ea commodo consequat duis aute irure in
reprehenderit voluptate velit esse cillum eu fugiat nulla pariatur excepteur sint occaecat cupidatat non proident sunt culpa qui
officia deserunt mollit anim id est laborum""".split())
_WORD_RE = re.compile(r'[A-Za-z]+')


def _is_lorem(text: str) -> bool:
    """Lorem ipsum(ダミー文)の語彙だけでできた英文か。語順や語尾をシャッフルされても、語彙は同じなので見分けられる。
    普通の英文は「in」「sit」「do」などが少し混ざる程度(1〜2割)なので当たらない。"""
    t = _URL_RE.sub(' ', html.unescape(text or ''))
    ws = [w.lower() for w in _WORD_RE.findall(t)]
    if len(ws) < LOREM_MIN_WORDS:
        return False
    hit = sum(1 for w in ws if w in _LOREM_WORDS)
    return hit / len(ws) >= LOREM_RATIO


_LOOP_RE = re.compile(r'(.{%d,%d}?)\1{4,}' % (LOOP_UNIT_MIN, LOOP_UNIT_MAX))


_TAIL_RE = re.compile(r'[^\w\s]\s*[A-Za-z0-9]{4,10}\s*$')    # Botが末尾に付ける「絵文字+ランダムな短い文字列」(同文判定よけ)


def _smallest_period(t: str) -> int:
    """文字列 t の最小周期(KMP法のO(n))。最後が途中で切れていてもよい。周期がなければ len(t) を返す。"""
    n = len(t)
    pi = [0] * n
    k = 0
    for i in range(1, n):
        while k and t[i] != t[k]:
            k = pi[k - 1]
        if t[i] == t[k]:
            k += 1
        pi[i] = k
    return n - pi[-1] if n else 0


def _is_looping(text: str) -> bool:
    """同じ塊のくり返しが文面の大半を占めているか。2通りで見る。
      ① 4〜80文字の塊が5回以上つながった部分が、文面の6割以上(塊に4種類以上の文字)
      ② 文面全体が、長さを問わない1つの塊の周期的なくり返し(100文字以上・2.5周以上)。塊が長くても、末尾に付く「絵文字+短い文字列」があっても見つける
    「wwww」「草草草」のような1〜3種類の文字の連打は対象外。"""
    t = _URL_RE.sub('', html.unescape(text or ''))
    t = re.sub(r'>>\d+', '', t)
    t = _TAIL_RE.sub('', t.rstrip())
    t = ''.join(t.split())[:600]
    # ② 周期
    if len(t) >= PERIOD_MIN_LEN:
        for body in (t, t[:-10]):           # 末尾の端数が残っていても通り抜けないよう、少し削った版でも見る
            if len(body) < PERIOD_MIN_LEN:
                continue
            per = _smallest_period(body)
            if per >= LOOP_UNIT_MIN and len(body) / per >= PERIOD_REPEATS and len(set(body[:per])) >= LOOP_MIN_DISTINCT:
                return True
    # ① 部分的なくり返し
    t = t[:300]
    if len(t) < LOOP_MIN_LEN:
        return False
    covered = sum(len(m.group(0)) for m in _LOOP_RE.finditer(t) if len(set(m.group(1))) >= LOOP_MIN_DISTINCT)
    return covered / len(t) >= LOOP_COVER


def _is_mojibake(text: str) -> bool:
    """文字化け(「縺ｧ縺ｨ縺…」)の文面か。UTF-8のひらがな・カタカナをShift_JISで読むと「縺」「繧」「繝」「縲」だらけになる。"""
    t = ''.join(html.unescape(text or '').split())
    if not t:
        return False
    n = sum(1 for c in t if c in MOJI_CHARS)
    return n >= MOJI_MIN_COUNT and n / len(t) >= MOJI_RATIO


def _gibberish_kind(text: str):
    """'gibberish'(ランダム文字列・Lorem ipsum・文字化け) / 'looping'(同じ塊のくり返し) / None。
    くり返しは人の顔文字連打やコピペでも起きるので、ランダム文字列とは別の種類として返す。"""
    if _is_ascii_noise(text) or _is_random_script(text) or _is_lorem(text) or _is_mojibake(text):
        return 'gibberish'
    if _is_looping(text):
        return 'looping'
    return None


def _is_gibberish(text: str) -> bool:
    return _gibberish_kind(text) is not None


def _too_fast_for_human(content, keys, age, now) -> bool:
    """文字数 ÷ 経過時間 が速すぎるか。経過時間は「ページ表示から」と「同じ端末の前回の投稿から」の短いほう。
    どちらも分からない(初めての投稿でフォームトークンなし)ときは判定しない。内容は見ないので、文面を毎回変えるBotにも効く。
    貼り付けでも引っかかりうるので、ここでは「1回確認」の理由にするだけで、いきなり止めない。"""
    n = len(''.join(html.unescape(content or '').split()))
    if n < TYPING_MIN_CHARS:
        return False
    gaps = []
    if age is not None:
        gaps.append(age)
    for k in keys:
        dq = _posts.get(k)
        if dq:
            gaps.append(now - dq[-1])
    if not gaps:
        return False
    return n / max(min(gaps), 1.0) > TYPING_MAX_CPS


def attack_mode(now=None) -> bool:
    return (now if now is not None else _now()) < _attack_until


# =========================================================
# フォームトークン(ハニーポットと組み合わせる。無い/古いトークンは「違反」にしない=キャッシュしたページや旧クライアントを巻き込まない)
# =========================================================
def issue_form_token(ts=None) -> str:
    ts = str(int(ts if ts is not None else time.time()))
    sig = hmac.new(FORM_SECRET, ts.encode(), hashlib.sha256).hexdigest()[:20]
    return f'{ts}.{sig}'


def _form_age(tok):
    """署名が正しければ「ページ表示からの経過秒」。それ以外はNone(判定材料にしない)。"""
    try:
        ts, sig = (tok or '').split('.', 1)
        good = hmac.new(FORM_SECRET, ts.encode(), hashlib.sha256).hexdigest()[:20]
        if not hmac.compare_digest(sig, good):
            return None
        age = time.time() - int(ts)
        return age if 0 <= age <= FORM_TOKEN_TTL else None
    except Exception:
        return None


# =========================================================
# Turnstile
# =========================================================
_http = None


async def _verify_turnstile(response: str, ip) -> bool:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=4.0)
    try:
        r = await _http.post('https://challenges.cloudflare.com/turnstile/v0/siteverify',
                             data={'secret': TURNSTILE_SECRET, 'response': response, 'remoteip': ip or ''})
        return bool(r.json().get('success'))
    except Exception as e:
        print(f'[flood_guard] Turnstile確認に失敗: {e}')
        return False


async def _gate(keys, ipk, ip, now, reasons, turnstile_token, campaign_wait=0):
    """確認が必要な理由(reasons)があるとき、確認を通ったか調べる。通れば None、止めるなら Decision を返す。
    Turnstileが使えない/未設定のときは、締め出さずに「スローレーン」へ落とす(通る人は通り、量だけが絞られる)。"""
    if not reasons or _is_verified(keys, now):
        return None
    rs = ','.join(reasons)
    if TURNSTILE_SECRET and turnstile_token:
        dq = _verify_calls.setdefault(keys[0], deque())
        _slide(dq, now, 60.0)
        if len(dq) >= VERIFY_CALLS_PER_MIN:
            return Decision('wait', 30, 'verify_rate', '確認の試行が多すぎます。少し待ってからお試しください。')
        dq.append(now)
        if await _verify_turnstile(turnstile_token, ip):
            for k in keys:
                _verified[k] = now + VERIFY_TTL
                _strikes.pop(k, None)
                _muted.pop(k, None)
            return None
        return Decision('challenge', 0, 'turnstile_failed', '確認に失敗しました。もう一度お試しください。')
    if TURNSTILE_SECRET:
        return Decision('challenge', 0, rs, 'ボットでないことを確認してください。')

    # ---- Turnstile未設定: スローレーン ----
    if campaign_wait:
        return Decision('wait', campaign_wait, rs, f'同じ文面が多数の端末から送られています。{campaign_wait}秒お待ちください。')
    dq = _posts.get(keys[0])
    if dq and now - dq[-1] < FALLBACK_WAIT:
        w = math.ceil(FALLBACK_WAIT - (now - dq[-1]))
        return Decision('wait', w, rs, f'投稿が集中しています。{w}秒お待ちください。')
    population = 'attack' in reasons or 'churn' in reasons or 'hot_ip' in reasons
    if population:
        idq = _lane_ip.setdefault(ipk, deque())
        _slide(idq, now, FALLBACK_WAIT)
        if len(idq) >= FALLBACK_IP_POSTS:
            w = math.ceil(FALLBACK_WAIT - (now - idq[0]))
            return Decision('wait', w, rs, f'投稿が集中しています。{w}秒お待ちください。')
        if 'attack' in reasons:
            _slide(_lane_global, now, 10.0)
            if len(_lane_global) >= FALLBACK_GLOBAL_POSTS:
                return Decision('wait', 5, rs, '投稿が集中しています。5秒お待ちください。')
            _lane_global.append(now)
        idq.append(now)
    return None


# =========================================================
# 本体: レスの投稿チェック
# =========================================================
async def check_post(ip, token, dev, content, thread_id=0, *, is_member=False,
                     form_token=None, honeypot=None, turnstile_token=None) -> Decision:
    """投稿してよいか判定する。'ok' のときだけ1回分を記録する。運営(staff)には呼ばないこと。"""
    global _attack_until
    now = _now()
    if ip in security_guard.TRUSTED_IPS:
        return _OK
    _maybe_prune(now)
    keys, ipk, anon = _keys(ip, token, dev)
    primary = keys[0]

    # --- 自動化の痕跡 ---
    if honeypot and not is_member:
        _strike(keys, now, 1)
        return Decision('reject', 0, 'honeypot', '投稿できませんでした。')
    age = _form_age(form_token)
    if age is not None and age < FORM_MIN_FILL:
        _strike(keys, now, 2)
        return Decision('wait', 3, 'too_fast', '操作が速すぎます。少し待ってからお試しください。')

    kind = _gibberish_kind(content)
    if kind == 'looping':
        _strike(keys, now, 2)
        return Decision('reject', 0, 'looping', '同じ文字や文章のくり返しが長すぎるため、投稿できませんでした。')
    if kind:
        # ランダム文字列の連投(ボット)。内容そのものが決め手なので、IPやcookieを変えて来ても同じように止まる。
        _strike(keys, now, GIB_STRIKE_WEIGHT)
        _mark_hot(ipk, now)
        if _strike_count(keys, now) >= STRIKES_FOR_MUTE and not _is_verified(keys, now):
            # 繰り返す端末は、普通の文面を混ぜて投稿してもしばらく止める(確認を通った端末は除く)
            for k in keys:
                _muted[k] = now + MUTE_SECONDS
        _slide(_gib_site, now, GIB_ATTACK_WINDOW)
        _gib_site.append(now)
        if len(_gib_site) >= GIB_ATTACK_COUNT:
            if not attack_mode(now):
                print('[flood_guard] 意味のない文字列の連投を検知。攻撃モードに入りました(新規端末の投稿に確認を求めます)')
            _attack_until = max(_attack_until, now + ATTACK_SECONDS)
        return Decision('reject', 0, 'gibberish', '投稿できませんでした。')

    verified = _is_verified(keys, now)
    if not verified and any(_muted.get(k, 0) > now for k in keys):
        w = int(max(_muted.get(k, 0) for k in keys) - now) + 1
        return Decision('wait', w, 'muted', f'投稿が集中しています。{w}秒ほどお待ちください。')

    # --- ペース ---
    trusted = _is_trusted(keys, is_member, now)
    if anon:
        limits = ANON_LIMITS
    elif trusted or verified:
        limits = REPLY_LIMITS
    else:
        limits = NEW_DEVICE_LIMITS       # 新規端末は少し厳しめ(常連・会員・確認済みは従来どおり)
    wait, hard = _pace_wait(keys, now, limits, REPLY_MIN_INTERVAL)
    if wait:
        if hard:
            _strike(keys, now)
        return Decision('wait', wait, 'pace', f'連続投稿はできません。{wait}秒お待ちください。')

    # --- 内容 ---
    n = _norm(content)
    g = _grams(n)
    h = hashlib.sha1(n.encode()).hexdigest()[:16] if len(n) >= MIN_NORM_LEN else None
    # 一斉コピペ用の指紋: 長い文面は先頭40文字で比べる(末尾だけランダムに変える手口でもすり抜けない)
    ch = hashlib.sha1(n[:40].encode()).hexdigest()[:16] if len(n) >= 40 else h
    reasons = []
    if h:
        for k in keys:
            dq = _hist.get(k)
            if not dq:
                continue
            _slide_t(dq, now, DUP_WINDOW)
            same = sum(1 for _t, hh, gg in dq if hh == h or (g is not None and _jaccard(g, gg) >= SIMILAR_THRESHOLD))
            if same >= DUP_PER_ID - 1:
                _strike(keys, now)
                return Decision('wait', DUP_WAIT, 'duplicate', f'同じ内容の連続投稿はできません。{DUP_WAIT}秒お待ちください。')
        if len(n) >= CAMPAIGN_MIN_LEN:
            cdq = _campaign.setdefault(ch, deque())
            _slide_t(cdq, now, CAMPAIGN_WINDOW)
            if len({kk for _t, kk in cdq} | {primary}) >= CAMPAIGN_IDS:
                _campaign_block[ch] = now + CAMPAIGN_BLOCK
            if _campaign_block.get(ch, 0) > now:
                reasons.append('campaign')

    # --- 確認が必要か ---
    if not trusted and not verified and _hot_ip.get(ipk, 0) > now:
        reasons.append('hot_ip')       # 悪質な端末が出たIPの、常連でない端末(IDを作り直して戻ってきた荒らしを含む)
    if not trusted and not verified and _too_fast_for_human(content, keys, age, now):
        reasons.append('typing')
    if _strike_count(keys, now) >= STRIKES_FOR_CHALLENGE:
        reasons.append('strikes')
    if _is_robotic(keys, now):
        reasons.append('robotic')
    _slide(_site_posts, now, 30.0)
    if len(_site_posts) >= ATTACK_POSTS_30S:
        if not attack_mode(now):
            print('[flood_guard] 攻撃モードに入りました(新規端末の投稿に確認を求めます)')
        _attack_until = now + ATTACK_SECONDS
    if attack_mode(now) and not trusted:
        reasons.append('attack')
        if age is None:          # 攻撃中だけ: ページを開かず直接POSTしてくる(署名つきフォームトークンなし)新規端末は確認の対象
            reasons.append('noform')
    if not trusted and not verified:
        idq = _ip_ids.setdefault(ipk, deque())
        _slide_t(idq, now, CHURN_WINDOW)
        ids = {kk for _t, kk in idq} | {primary}
        fast = sum(1 for _t, _k in idq if now - _t <= 60.0)
        if len(ids) >= CHURN_IDS and len(ids) / (len(idq) + 1) >= CHURN_RATIO and fast >= CHURN_RATE_60S:
            reasons.append('churn')

    camp_wait = int(_campaign_block.get(ch, 0) - now) + 1 if (h and 'campaign' in reasons) else 0
    blocked = await _gate(keys, ipk, ip, now, reasons, turnstile_token, camp_wait)
    if blocked:
        if blocked.action == 'challenge' and _strike_count(keys, now) >= STRIKES_FOR_MUTE:
            for k in keys:
                _muted[k] = now + MUTE_SECONDS
            _mark_hot(ipk, now)
            print(f'[flood_guard] {primary[0]}:{str(primary[1])[:10]} を {MUTE_SECONDS}秒ミュート(確認を通らず悪質な行動を繰り返した)')
        return blocked

    # --- 記録(ここまで通った投稿だけ) ---
    for k in keys:
        _posts.setdefault(k, deque()).append(now)
        _hist.setdefault(k, deque(maxlen=3)).append((now, h or '', g))
        s = _seen.get(k)
        if s is None:
            _seen[k] = [now, 1]
        else:
            s[1] += 1
    _site_posts.append(now)
    if h and len(n) >= CAMPAIGN_MIN_LEN:
        _campaign.setdefault(ch, deque()).append((now, primary))
    if not trusted and not verified:
        _ip_ids.setdefault(ipk, deque()).append((now, primary))
    return _OK


async def check_register(ip, form_token=None, honeypot=None, turnstile_token=None) -> Decision:
    """新規登録の送信がボットでないか確認する(app.py の /register から呼ぶ)。
      ・ハニーポット欄に入力がある → 拒否
      ・署名つきフォームトークンが無い/古い(=ページを開かずに直接POST) → 拒否
      ・ページ表示から REGISTER_MIN_FILL 秒未満 → 拒否
      ・Turnstile が設定されている(TURNSTILE_SECRET / TURNSTILE_SITEKEY)ときは、通ったことを必須にする
    登録数の制限(端末・IPごと)はDBで数えるため app.py 側で行う。"""
    if ip in security_guard.TRUSTED_IPS:
        return _OK
    if honeypot:
        return Decision('reject', 0, 'honeypot', '登録できませんでした。')
    age = _form_age(form_token)
    if age is None:
        return Decision('reject', 0, 'no_form', 'ページの有効期限が切れました。読み込み直してから、もう一度お試しください。')
    if age < REGISTER_MIN_FILL:
        return Decision('reject', 0, 'too_fast', '入力が速すぎます。少し待ってからもう一度お試しください。')
    if TURNSTILE_SECRET:
        if not turnstile_token:
            return Decision('reject', 0, 'no_turnstile', '「ボットでないことの確認」を完了してから登録してください。'
                            '表示されない場合は、広告ブロッカーやネットワークの制限が原因のことがあります。別のブラウザや回線でもお試しください。')
        # remoteip は渡さない(任意の項目)。ページを開いてから送信するまでにIPが変わる人(回線の切り替え・回転するプロキシ)を弾かないため。
        if not await _verify_turnstile(turnstile_token, None):
            return Decision('reject', 0, 'turnstile_failed', '確認に失敗しました。もう一度お試しください。')
    return _OK


def decision_response(dec: Decision):
    """app.py の json_resp に渡す (本文dict, HTTPステータス)。"""
    if dec.action == 'wait':
        return {'success': False, 'error': dec.message, 'retry_after': dec.wait}, 429
    if dec.action == 'challenge':
        return {'success': False, 'challenge': 'turnstile', 'sitekey': TURNSTILE_SITEKEY, 'error': dec.message}, 403
    return {'success': False, 'error': dec.message or '投稿できませんでした。'}, 400


def snapshot() -> dict:
    """管理画面やログで状況を見る用。"""
    now = _now()
    return {'attack_mode': attack_mode(now), 'tracked_keys': len(_posts), 'verified': sum(1 for v in _verified.values() if v > now),
            'muted': sum(1 for v in _muted.values() if v > now), 'ws_total': _ws_total,
            'campaign_blocked': sum(1 for v in _campaign_block.values() if v > now),
            'gibberish_1min': len(_gib_site), 'hot_ips': sum(1 for v in _hot_ip.values() if v > now)}


# =========================================================
# WebSocket の同時接続数
# =========================================================
def ws_acquire(ip, token) -> bool:
    """接続してよいなら True を返して1本分を数える。切断時は必ず ws_release を呼ぶ。"""
    global _ws_total
    if _ws_total >= WS_TOTAL:
        return False
    ipk = security_guard.ip_key(ip) if ip else 'unknown'
    if security_guard.valid_token(token):
        keys = [(('wt', token), WS_PER_TOKEN), (('wi', ipk), WS_PER_IP)]
    else:
        keys = [(('wa', ipk), WS_PER_ANON_IP)]
    if any(_ws_count.get(k, 0) >= cap for k, cap in keys):
        return False
    for k, _cap in keys:
        _ws_count[k] = _ws_count.get(k, 0) + 1
    _ws_total += 1
    return True


def ws_release(ip, token):
    global _ws_total
    ipk = security_guard.ip_key(ip) if ip else 'unknown'
    keys = [('wt', token), ('wi', ipk)] if security_guard.valid_token(token) else [('wa', ipk)]
    for k in keys:
        n = _ws_count.get(k, 0) - 1
        if n > 0:
            _ws_count[k] = n
        else:
            _ws_count.pop(k, None)
    _ws_total = max(0, _ws_total - 1)


# =========================================================
# メモリ掃除(check_post から1分に1回だけ走る)
# =========================================================
def _maybe_prune(now):
    global _last_prune
    if now - _last_prune < 60.0:
        return
    _last_prune = now
    for table, ttl in ((_posts, 700.0), (_strikes, STRIKE_WINDOW + 60), (_verify_calls, 120.0)):
        for k in [k for k, dq in table.items() if not dq or now - dq[-1] > ttl]:
            table.pop(k, None)
    for table in (_hist, _campaign, _ip_ids):
        for k in [k for k, dq in table.items() if not dq or now - dq[-1][0] > 700.0]:
            table.pop(k, None)
    _slide(_gib_site, now, GIB_ATTACK_WINDOW)
    for k in [k for k, dq in _lane_ip.items() if not dq or now - dq[-1] > 60.0]:
        _lane_ip.pop(k, None)
    for table in (_muted, _verified, _campaign_block, _hot_ip):
        for k in [k for k, t in table.items() if t < now]:
            table.pop(k, None)
    for k in [k for k, s in _seen.items() if now - s[0] > 86400.0]:
        _seen.pop(k, None)
    # 最後の砦: どの表も件数の上限を超えたら、古いものから半分まで捨てる(荒らしが端末を大量に作ってもメモリが膨らまない)
    for table in (_posts, _hist, _strikes, _verify_calls, _campaign, _ip_ids, _lane_ip):
        if len(table) > TRACK_MAX_KEYS:
            def _last(k, t=table):
                v = t[k][-1] if t[k] else 0
                return v[0] if isinstance(v, tuple) else v
            for k in sorted(table, key=_last)[:len(table) - TRACK_MAX_KEYS // 2]:
                table.pop(k, None)
    if len(_seen) > TRACK_MAX_KEYS:
        for k in sorted(_seen, key=lambda x: _seen[x][0])[:len(_seen) - TRACK_MAX_KEYS // 2]:
            _seen.pop(k, None)
