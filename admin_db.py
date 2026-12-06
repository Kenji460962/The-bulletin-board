"""管理画面: データベースの閲覧と編集(admin専用)。

守っていること:
- adminだけが使える。さらに「書き換え」では、その場で自分のパスワードの再入力を求める
  (セッションが盗まれたり偽造されても、パスワードを知らなければ書き換えられない)。
- 自由なSQL入力欄は無い。行の追加も無い。行の削除は「一覧で選んだ行」か「絞り込み結果」だけ(下記)。
- パスワード・トークン・メール等に当たる列は、表示も編集もしない。
- 権限に関わる列(role 等)は編集できない。DM・グループ発言・メール認証のテーブルは見えない。
- 履歴・金銭まわりのテーブルは「閲覧のみ」。
- 画面を開いたあとに他で更新された値は、巻き戻さない(古い画面での上書きを拒否する)。
- 書き換えは1行ずつ、変更した列だけ。変更前→後を admin_audit_log に残す。
- CSRFトークン、CSP、クリックジャッキング対策。
- 1ページ51件までしか読まない(DB接続が1本なので、重い検索でサイト全体が止まるのを防ぐ)。
- 環境変数 ADMIN_DB_READONLY=1 で、編集と削除を一括で無効にできる。

行の削除(まとめて削除):
- 一覧のチェックボックスで選んだ行(最大200件)、または絞り込み結果すべて(最大1000件)を削除できる。
- 必ず確認画面(対象の一覧つき)を挟み、そのうえで自分のパスワードを再入力する。CSRFトークンも必須。
- 閲覧のみのテーブル・複合主キーのテーブル・DELETE_BLOCKED_TABLES のテーブルは削除できない。
- users などで role が admin の行と、ログイン中の自分自身の行は、選択に含まれていると削除できない。
- 1回の削除は1トランザクション。件数が合わなければ全部取り消す。
- 削除した行の中身(伏せ列は除く)を admin_delete_log に残す。
- 環境変数 ADMIN_DB_DELETE=0 で、削除だけを無効にできる。ADMIN_DB_DELETE_BLOCK=表1,表2 で削除禁止の表を足せる。
"""
import html
import json
import math
import os
import re
import secrets
import time
from urllib.parse import parse_qsl, quote, urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

router = APIRouter()

_get_conn = None
_lock = None
_client_ip = None
_verify_pw = None
_fails = {}                      # 再入力に失敗した時刻(総当たり対策): {キー: [時刻, ...]}
MAX_FAILS, FAIL_WINDOW = 5, 600  # 10分に5回失敗したら、10分ロック

PAGE_SIZE = 50
SENSITIVE_COL_RE = re.compile(r"pass|hash|token|secret|salt|mail|session|cookie|key|otp|fp", re.I)
LOCKED_COL_RE = re.compile(r"^(role|staff_role|is_admin|is_staff|is_mod|is_moderator)$", re.I)
PRIVATE_TABLES = {"dm_messages", "dm_conversations", "group_messages", "email_tokens"}
READONLY_TABLES = {
    "point_history", "casino_bets", "casino_sessions", "adem_conversions",
    "market_purchases", "page_views", "active_users", "admin_audit_log", "admin_delete_log",
}
DELETE_BLOCKED_TABLES = {"members", "accounts", "staff", "staffs", "staff_accounts"}   # 削除禁止(users は下の保護つきで削除できる)
MAX_DELETE_SELECTED, MAX_DELETE_FILTER, PREVIEW_ROWS = 200, 1000, 20
MONEY_COL_RE = re.compile(r"point|balance|coin|chip|money|bank", re.I)
AUDIT_DDL = """CREATE TABLE IF NOT EXISTS admin_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL, staff_name TEXT, member_id TEXT, ip TEXT,
    tbl TEXT NOT NULL, pk TEXT NOT NULL, col TEXT NOT NULL, old_value TEXT, new_value TEXT)"""
DELETE_LOG_DDL = """CREATE TABLE IF NOT EXISTS admin_delete_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL, staff_name TEXT, member_id TEXT, ip TEXT,
    tbl TEXT NOT NULL, pk TEXT NOT NULL, row_json TEXT)"""

APP_MANAGED_TABLES = {"users", "threads", "replies", "market_items"}
_LIST_KEYS = ("col", "val", "op", "before")


def _app_note(table) -> str:
    if table not in APP_MANAGED_TABLES:
        return ""
    return ("<div class='warn'>この表は、管理画面の「直接対応」や通報からの削除だと関連するデータも一緒に整理されます。"
            "ここで消すと、関連する行が残ることがあります。</div>")


def _list_qs(src) -> str:
    """一覧の絞り込み・ページ位置だけを取り出して、戻り先用のクエリ文字列にする。"""
    return urlencode([(k, str(src.get(k, ""))[:200]) for k in _LIST_KEYS if str(src.get(k, "")) != ""])


def _clean_ret(ret) -> str:
    return urlencode([(k, v[:200]) for k, v in parse_qsl(str(ret or "")[:600]) if k in _LIST_KEYS and v != ""])


def _back_url(table, ret) -> str:
    q = _clean_ret(ret)
    return f"/admin/db/{quote(table)}" + (("?" + q) if q else "")


_LIST_JS = r"""<script>(function(){var a=document.getElementById('all'),box=[].slice.call(document.querySelectorAll('.sel')),last=-1,cnt=document.getElementById('cnt');
function upd(){var n=box.filter(function(c){return c.checked;}).length;if(cnt)cnt.textContent=n?n+'件選択中':'';var s=document.querySelector('button.del[value=selected]');if(s)s.disabled=!n;}
if(a)a.addEventListener('change',function(){box.forEach(function(c){c.checked=a.checked;});upd();});
box.forEach(function(c,i){c.addEventListener('click',function(e){if(e.shiftKey&&last>=0){var lo=Math.min(i,last),hi=Math.max(i,last);for(var k=lo;k<=hi;k++)box[k].checked=c.checked;}last=i;upd();});});upd();})();</script>"""
_EDIT_JS = r"""<script>(function(){var f=document.getElementById('f'),chn=document.getElementById('chn');
function nullcb(t){return f.querySelector('[name="n_'+t.name.slice(2)+'"]');}
function isChg(t){var cb=nullcb(t),toNull=cb&&cb.checked,was=t.dataset.null==='1';return toNull?!was:(was?t.value!=='':t.value!==t.dataset.old);}
function size(t){t.style.height='auto';t.style.height=Math.min(t.scrollHeight+2,360)+'px';}
function mark(){var n=0;f.querySelectorAll('textarea[name^=f_]').forEach(function(t){var c=isChg(t);t.classList.toggle('chg',c);if(c)n++;});if(chn)chn.textContent=n?n+'項目を変更中':'';}
f.querySelectorAll('textarea[name^=f_]').forEach(function(t){size(t);t.addEventListener('input',function(){var cb=nullcb(t);if(cb&&t.value!=='')cb.checked=false;size(t);mark();});});
f.querySelectorAll('input[name^=n_]').forEach(function(c){c.addEventListener('change',mark);});mark();
f.addEventListener('submit',function(e){var ch=[];f.querySelectorAll('textarea[name^=f_]').forEach(function(t){if(!isChg(t))return;var n=t.name.slice(2),cb=nullcb(t);ch.push(n+': '+t.dataset.old+' → '+((cb&&cb.checked)?'NULL':t.value));});
if(!ch.length){alert('変更がありません');e.preventDefault();return;}
if(!confirm('次の内容で書き換えます:\n\n'+ch.join('\n')))e.preventDefault();});})();</script>"""
_TABLE_JS = ("<script>var f=document.getElementById('tf');f.addEventListener('input',function(){var s=f.value.trim().toLowerCase();"
             "document.querySelectorAll('.tl li').forEach(function(li){li.hidden=!!s&&li.textContent.toLowerCase().indexOf(s)<0;});});</script>")


def init(get_conn, lock, client_ip, verify_pw):
    global _get_conn, _lock, _client_ip, _verify_pw
    _get_conn, _lock, _client_ip, _verify_pw = get_conn, lock, client_ip, verify_pw


# ---------------- 共通 ----------------
def _q(name) -> str:
    """識別子(テーブル名・列名)を安全に引用する。"""
    return '"' + str(name).replace('"', '""') + '"'


def _is_admin(request: Request) -> bool:
    return request.session.get("staff_role") == "admin"


def _edit_enabled() -> bool:
    return os.environ.get("ADMIN_DB_READONLY", "0") != "1"


def _delete_enabled() -> bool:
    return _edit_enabled() and os.environ.get("ADMIN_DB_DELETE", "1") != "0"


def _delete_blocked() -> set:
    extra = {x.strip() for x in os.environ.get("ADMIN_DB_DELETE_BLOCK", "").split(",") if x.strip()}
    return DELETE_BLOCKED_TABLES | extra


def _csrf(request: Request) -> str:
    tok = request.session.get("admin_db_csrf")
    if not tok:
        tok = secrets.token_urlsafe(24)
        request.session["admin_db_csrf"] = tok
    return tok


def _e(v) -> str:
    return html.escape("" if v is None else str(v), quote=True)


CSS = """
:root{color-scheme:dark}
body{font-family:system-ui,-apple-system,'Hiragino Sans','Yu Gothic UI',Meiryo,sans-serif;margin:0;padding:14px;background:#121314;color:#ecece9;line-height:1.6}
a{color:#6fb3a8} h1{font-size:1.15rem;margin:.2rem 0 .8rem} h1 small{color:#9a9fa5;font-weight:400} .bar{margin-bottom:12px;font-size:.9rem;color:#6c7177}
.wrap{overflow-x:auto;background:#1b1d1f;border:1px solid #2d3135;border-radius:10px}
table{border-collapse:collapse;font-size:.85rem;min-width:100%} th,td{padding:7px 10px;border-bottom:1px solid #232629;text-align:left;vertical-align:top;white-space:nowrap}
th{background:#25282b;position:sticky;top:0;color:#9a9fa5} tr:hover td{background:#202326} td.m,td.n{color:#6c7177} td.n{font-style:italic}
.tag{display:inline-block;font-size:.72rem;padding:1px 8px;border-radius:9px;background:rgba(111,179,168,.14);color:#6fb3a8;margin-left:6px}
.tag.ro{background:#2a2d31;color:#9a9fa5} .tag.no{background:rgba(224,168,74,.14);color:#e0a84a}
.warn,.err,.ok{padding:8px 12px;border-radius:8px;margin:8px 0;font-size:.88rem}
.warn{background:rgba(224,168,74,.1);border:1px solid rgba(224,168,74,.4)} .err{background:rgba(229,100,95,.12);border:1px solid rgba(229,100,95,.5)} .ok{background:rgba(98,192,138,.12);border:1px solid rgba(98,192,138,.45)}
label{display:block;font-weight:600;margin-top:12px;font-size:.88rem} label small{font-weight:400;color:#9a9fa5}
textarea,input[type=text],input[type=password],input[type=search],select{width:100%;box-sizing:border-box;padding:8px;border:1px solid #3a3f44;border-radius:8px;font:inherit;background:#121314;color:#ecece9}
textarea{min-height:2.6em;resize:vertical} .dis{background:#1b1d1f;color:#6c7177} code{background:#25282b;padding:1px 6px;border-radius:5px}
button{padding:9px 18px;border:0;border-radius:8px;background:#6fb3a8;color:#04121c;font:inherit;font-weight:700;cursor:pointer;margin-top:14px}
button.del{background:#e5645f;color:#fff} button.sub{background:#6b7280;color:#fff} button:disabled{opacity:.4;cursor:not-allowed}
form.s{display:flex;gap:8px;flex-wrap:wrap;align-items:center} form.s select,form.s input[type=text]{width:auto} .pg{margin-top:12px} td.c,th.c{width:1%;text-align:center}
.tl{list-style:none;padding:0;margin:12px 0;display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:8px}
.tl li{background:#1b1d1f;border:1px solid #2d3135;border-radius:10px;padding:10px 12px;word-break:break-all} .tl a{text-decoration:none;font-weight:700}
.chg{border-color:#e0a84a !important;background:#2a2417 !important} .cnt{color:#9a9fa5;margin-left:10px;font-size:.85rem}
.foot{position:sticky;bottom:0;background:#121314;border-top:1px solid #2d3135;margin:18px -14px 0;padding:10px 14px 14px}
.kv th{width:1%;background:transparent;position:static} .kv td{white-space:pre-wrap;word-break:break-word}
@media(max-width:640px){button{padding:12px 18px}}
"""
SEC_HEADERS = {
    "Cache-Control": "no-store", "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": ("default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
}


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    doc = (f"<!doctype html><html lang='ja'><head><meta charset='utf-8'>"
           f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
           f"<meta name='robots' content='noindex,nofollow'><meta name='color-scheme' content='dark'><title>{_e(title)}</title><style>{CSS}</style></head>"
           f"<body><div class='bar'><a href='/admin'>← 管理画面</a> / <a href='/admin/db'>データベース</a></div>{body}</body></html>")
    return HTMLResponse(doc, status_code=status, headers=dict(SEC_HEADERS))


def _deny(request: Request):
    return _page("権限がありません", "<h1>権限がありません</h1><p>この画面は admin のみ使えます。</p>", 403)


async def _tables(conn):
    cur = await conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
    try:
        return [r[0] for r in await cur.fetchall() if r[0] not in PRIVATE_TABLES]
    finally:
        await cur.close()


async def _columns(conn, table):
    cur = await conn.execute(f"PRAGMA table_info({_q(table)})")
    try:
        rows = await cur.fetchall()
    finally:
        await cur.close()
    return [{"name": r[1], "type": (r[2] or "").upper(), "notnull": bool(r[3]), "pk": r[5]} for r in rows]


def _pk_of(cols):
    pks = [c for c in cols if c["pk"] > 0]
    if len(pks) == 1:
        return pks[0]["name"]
    if not pks:
        return "rowid"
    return None            # 複合主キーは扱わない(閲覧のみ)


def _hidden(col: str) -> bool:
    return bool(SENSITIVE_COL_RE.search(col))


def _fixed(c, v=None) -> bool:
    """編集させない列か(主キー以外の理由)。"""
    return (_hidden(c["name"]) or bool(LOCKED_COL_RE.match(c["name"])) or c["type"] == "BLOB"
            or isinstance(v, (bytes, bytearray)))


def _cell(v) -> str:
    if v is None:
        return "<td class='n'>NULL</td>"
    if isinstance(v, (bytes, bytearray)):
        return f"<td class='m'>&lt;BLOB {len(v)}B&gt;</td>"
    s = str(v)
    return f"<td title='{_e(s[:500])}'>{_e(s if len(s) <= 80 else s[:80] + '…')}</td>"


# ---------------- 一覧 ----------------
@router.get("/admin/db")
async def db_tables(request: Request):
    if not _is_admin(request):
        return _deny(request)
    conn = await _get_conn()
    async with _lock:
        names = await _tables(conn)
    items = "".join(
        f"<li><a href='/admin/db/{quote(n)}'>{_e(n)}</a><br>"
        f"<span class='tag{' ro' if n in READONLY_TABLES else ''}' style='margin-left:0'>{'閲覧のみ' if n in READONLY_TABLES else '編集可'}</span>"
        + ("<span class='tag no'>削除不可</span>" if (n not in READONLY_TABLES and n in _delete_blocked()) else "") + "</li>"
        for n in names)
    note = "" if _edit_enabled() else "<div class='warn'>現在、編集は無効です(ADMIN_DB_READONLY=1)。</div>"
    return _page("データベース", f"<h1>データベース</h1>{note}<input type='search' id='tf' placeholder='テーブル名で絞り込み' autocomplete='off'><ul class='tl'>{items}</ul>{_TABLE_JS}")


@router.get("/admin/db/{table}")
async def db_rows(request: Request, table: str):
    if not _is_admin(request):
        return _deny(request)
    conn = await _get_conn()
    async with _lock:
        tnames = await _tables(conn)
        if table not in tnames:
            return _page("見つかりません", "<p>テーブルがありません。</p>", 404)
        cols = await _columns(conn, table)
        pk = _pk_of(cols)
        names = [c["name"] for c in cols]
        shown = [n for n in names if not _hidden(n)]
        qp = request.query_params
        fcol, fval = qp.get("col", ""), qp.get("val", "")
        fop = "like" if qp.get("op") == "like" else "eq"
        before = qp.get("before", "")
        # ページ分けの目印: 主キーが伏せ列(トークン等)のときは、値がリンクに出ないよう rowid を使う
        pgk = pk if (pk and not _hidden(pk)) else "rowid"
        sel = ", ".join(_q(n) for n in shown) if shown else "1"
        rows, used = None, None
        for key in (pgk, None):
            parts, params = [], []
            if fcol and fval != "" and fcol in shown:
                if fop == "like":
                    parts.append(f"{_q(fcol)} LIKE ? ESCAPE '\\'")
                    params.append("%" + fval.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
                else:
                    parts.append(f"{_q(fcol)} = ?"); params.append(fval)
            if key and before != "":
                parts.append(f"{_q(key)} < ?"); params.append(before)
            wh = ("WHERE " + " AND ".join(parts)) if parts else ""
            sql = (f"SELECT {sel}{', ' + _q(key) + ' AS __pk' if key else ''} FROM {_q(table)} {wh} "
                   f"{'ORDER BY ' + _q(key) + ' DESC' if key else ''} LIMIT {PAGE_SIZE + 1}")
            cur = None
            try:
                cur = await conn.execute(sql, params)
                rows, used = await cur.fetchall(), key
                break
            except Exception:
                continue              # WITHOUT ROWID のテーブルなど: 目印なしで先頭だけ出す
            finally:
                if cur is not None:
                    await cur.close()
        if rows is None:
            rows = []
    has_more = len(rows) > PAGE_SIZE
    rows = rows[:PAGE_SIZE]
    editable = _edit_enabled() and table not in READONLY_TABLES and pk is not None and not _hidden(pk)
    deletable = (_delete_enabled() and table not in READONLY_TABLES and table not in _delete_blocked()
                 and pk is not None and used is not None and used == pgk)
    why = ""
    if not deletable:
        if not _edit_enabled():
            why = "環境変数 ADMIN_DB_READONLY=1 のため、削除は無効です。"
        elif os.environ.get("ADMIN_DB_DELETE", "1") == "0":
            why = "環境変数 ADMIN_DB_DELETE=0 のため、削除は無効です。"
        elif table in READONLY_TABLES:
            why = "このテーブルは閲覧のみのため、削除できません。"
        elif table in _delete_blocked():
            why = "このテーブルは削除禁止に指定されています(admin_db.py の DELETE_BLOCKED_TABLES / 環境変数 ADMIN_DB_DELETE_BLOCK)。"
        elif pk is None:
            why = "主キーが複合のテーブルのため、削除できません。"
        else:
            why = "行を特定できないため(WITHOUT ROWID など)、削除できません。"
        why = f"<div class='warn'>削除ボタンが出ない理由: {_e(why)}</div>"
    head = ("<th class='c'><input type='checkbox' id='all' title='このページを全選択'></th>" if deletable else "") \
        + "".join(f"<th>{_e(n)}</th>" for n in shown) + ("<th></th>" if used is not None else "")
    listq = _list_qs(qp)
    retq = f"&ret={quote(listq)}" if listq else ""
    body = ""
    for r in rows:
        tds = (f"<td class='c'><input type='checkbox' class='sel' name='pk' value='{_e(r['__pk'])}'></td>" if deletable else "")
        tds += "".join(_cell(r[i]) for i in range(len(shown)))
        if used is not None:
            pkq = quote(str(r['__pk']))
            links = f"<a href='/admin/db/{quote(table)}/view?pk={pkq}{retq}'>詳細</a>"
            if editable and used == pk:
                links += f" <a href='/admin/db/{quote(table)}/edit?pk={pkq}{retq}'>編集</a>"
            tds += f"<td>{links}</td>"
        body += f"<tr>{tds}</tr>"
    masked = [n for n in names if _hidden(n)]
    mnote = f"<div class='warn'>伏せている列: {_e(', '.join(masked))}</div>" if masked else ""
    opts = "".join(f"<option value='{_e(n)}'{' selected' if n == fcol else ''}>{_e(n)}</option>" for n in shown)
    ops = (f"<select name='op'><option value='eq'{'' if fop == 'like' else ' selected'}>と一致</option>"
           f"<option value='like'{' selected' if fop == 'like' else ''}>を含む</option></select>")
    clear = f" <a href='/admin/db/{quote(table)}'>解除</a>" if (fcol and fval != "") else ""
    search = (f"<form class='s' method='get'>列 <select name='col'>{opts}</select> が "
              f"<input type='text' name='val' value='{_e(fval)}' placeholder='検索する値'> {ops} <button style='margin:0;padding:7px 14px'>絞り込み</button>{clear}</form>")
    nxt = ""
    if has_more and used and rows:
        q = f"before={quote(str(rows[-1]['__pk']))}"
        if fcol and fval != "":
            q += f"&col={quote(fcol)}&val={quote(fval)}"
            if fop == "like":
                q += "&op=like"
        nxt = f"<a href='/admin/db/{quote(table)}?{q}'>次の{PAGE_SIZE}件 →</a>"
    if before != "":
        hq = _list_qs({k: v for k, v in qp.items() if k != "before"})
        nxt = f"<a href='/admin/db/{quote(table)}{('?' + hq) if hq else ''}'>← 先頭へ</a> " + nxt
    if nxt:
        nxt = f"<div class='pg'>{nxt}</div>"
    hist = ""
    if table not in ("admin_audit_log", "admin_delete_log"):
        hl = [f"<a href='/admin/db/{h}?col=tbl&val={quote(table)}'>{lbl}</a>"
              for h, lbl in (("admin_audit_log", "変更履歴"), ("admin_delete_log", "削除履歴")) if h in tnames]
        hist = f"<div class='bar'>{' / '.join(hl)}</div>" if hl else ""
    tag = "<span class='tag ro'>閲覧のみ</span>" if not editable else "<span class='tag'>編集可</span>"
    done = qp.get("deleted", "")
    dnote = f"<div class='ok'>{_e(done)}件削除しました。</div>" if done.isdigit() else ""
    table_html = f"<div class='wrap' style='margin-top:10px'><table><tr>{head}</tr>{body}</table></div>"
    if deletable:
        filt = bool(fcol and fval != "" and fcol in shown and fop == "eq")
        hidden_f = (f"<input type='hidden' name='col' value='{_e(fcol)}'><input type='hidden' name='val' value='{_e(fval)}'>" if filt else "")
        btns = ("<div class='pg'><button class='del' name='mode' value='selected'>選択した行を削除…</button> <span id='cnt' class='cnt'></span>"
                + (f" <button class='del' name='mode' value='filter'>絞り込み結果をすべて削除…</button>" if filt else "") + "</div>")
        js = _LIST_JS
        table_html = (f"<form method='post' action='/admin/db/{quote(table)}/delete'>"
                      f"<input type='hidden' name='csrf' value='{_e(_csrf(request))}'><input type='hidden' name='step' value='preview'>"
                      f"{hidden_f}{table_html}{btns}</form>{js}")
    return _page(table, f"<h1>{_e(table)}{tag}</h1>{hist}{dnote}{why}{mnote}{search}{table_html}{nxt}")


@router.get("/admin/db/{table}/view")
async def db_view(request: Request, table: str):
    if not _is_admin(request):
        return _deny(request)
    pkval = request.query_params.get("pk", "")
    conn = await _get_conn()
    async with _lock:
        if table not in await _tables(conn):
            return _page("見つかりません", "<p>テーブルがありません。</p>", 404)
        pk = _pk_of(await _columns(conn, table))
        dk = pk if (pk and not _hidden(pk)) else "rowid"
        try:
            cols, row = await _load(conn, table, dk, pkval)
        except Exception:
            cols, row = [], None
    if row is None:
        return _page("見つかりません", "<p>その行はありません。</p>", 404)
    trs = ""
    for c in cols:
        n, v = c["name"], row.get(c["name"])
        shown = "●●●●" if _hidden(n) else ("NULL" if v is None else (f"<BLOB {len(v)}B>" if isinstance(v, (bytes, bytearray)) else str(v)))
        trs += f"<tr><th>{_e(n)}</th><td>{_e(shown)}</td></tr>"
    links = f"<a href='{_e(_back_url(table, request.query_params.get('ret', '')))}'>← 一覧に戻る</a>"
    if _edit_enabled() and table not in READONLY_TABLES and pk is not None and not _hidden(pk) and dk == pk:
        links += f" / <a href='/admin/db/{quote(table)}/edit?pk={quote(pkval)}'>編集</a>"
    return _page(f"{table} 詳細", f"<h1>{_e(table)} <small>({_e(dk)} = {_e(pkval)})</small></h1><div class='bar'>{links}</div>"
                 f"<div class='wrap'><table class='kv'>{trs}</table></div>")


# ---------------- 編集 ----------------
def _form(table, cols, row, pk, request, error="", notice=""):
    pkval = row[pk]
    ret = _clean_ret(getattr(request.state, "ret", ""))
    fields, money = "", False
    for c in cols:
        n = c["name"]
        v = row[n]
        if _hidden(n):
            fields += f"<label>{_e(n)} <small>(伏せ字・編集不可)</small></label><input type='text' class='dis' value='●●●●' disabled>"
            continue
        if MONEY_COL_RE.search(n):
            money = True
        sval = "" if v is None else str(v)
        if n == pk:
            note = " <small>(主キー・編集不可)</small>"
        elif LOCKED_COL_RE.match(n):
            note = " <small>(権限に関わる列・編集不可)</small>"
        elif _fixed(c, v):
            note = " <small>(BLOB・編集不可)</small>"
        else:
            note = ""
        label = f"<label>{_e(n)} <small>{_e(c['type'])}{' NOT NULL' if c['notnull'] else ''}</small>{note}</label>"
        if n == pk or _fixed(c, v):
            fields += f"{label}<input type='text' class='dis' value='{_e(sval)}' disabled>"
        else:
            null_cb = "" if c["notnull"] else f"<label style='font-weight:400'><input type='checkbox' name='n_{_e(n)}' {'checked' if v is None else ''}> NULLにする</label>"
            fields += (f"{label}<textarea name='f_{_e(n)}' data-old='{_e(sval)}' data-null='{1 if v is None else 0}'>{_e(sval)}</textarea>"
                       f"<input type='hidden' name='o_{_e(n)}' value='{_e(sval)}'>"
                       f"<input type='hidden' name='on_{_e(n)}' value='{1 if v is None else 0}'>{null_cb}")
    mw = "<div class='warn'>ポイント・残高などの列を含みます。アプリは履歴(point_history)とあわせて管理しているため、手で変えると記録と合わなくなることがあります。</div>" if money else ""
    msg = (f"<div class='err'>{_e(error)}</div>" if error else "") + (f"<div class='ok'>{_e(notice)}</div>" if notice else "")
    js = _EDIT_JS
    return (f"<h1>{_e(table)} を編集 <small>({_e(pk)} = {_e(pkval)})</small></h1>{msg}{mw}"
            f"<form id='f' method='post' action='/admin/db/{quote(table)}/edit' autocomplete='off'>"
            f"<input type='hidden' name='csrf' value='{_e(_csrf(request))}'><input type='hidden' name='pk' value='{_e(pkval)}'><input type='hidden' name='ret' value='{_e(ret)}'>"
            f"{fields}<div class='foot'><label style='margin-top:0'>あなたのパスワード <small>(書き換えの確認)</small></label>"
            f"<input type='password' name='admin_pw' autocomplete='current-password' required>"
            f"<button>書き換える</button> <span class='cnt' id='chn'></span> <a href='{_e(_back_url(table, ret))}'>戻る</a></div></form>{js}")


async def _load(conn, table, pk, pkval):
    cols = await _columns(conn, table)
    sel = "*" if pk != "rowid" else "rowid AS rowid, *"
    cur = await conn.execute(f"SELECT {sel} FROM {_q(table)} WHERE {_q(pk)} = ?", [pkval])
    cur.row_factory = None
    try:
        row = await cur.fetchone()
        desc = [d[0] for d in cur.description]
    finally:
        await cur.close()
    return cols, (dict(zip(desc, row)) if row else None)


def _coerce(col, raw):
    t = col["type"]
    if "INT" in t:
        v = int(raw.strip())
        if not (-(2 ** 63) <= v < 2 ** 63):
            raise ValueError("range")
        return v
    if any(x in t for x in ("REAL", "FLOA", "DOUB")):
        v = float(raw.strip())
        if not math.isfinite(v):
            raise ValueError("finite")
        return v
    return raw


async def _editable_ctx(conn, table):
    """編集できるテーブルか調べて (cols, pk) を返す。できないときは (None, エラー応答)。"""
    if table not in await _tables(conn) or table in READONLY_TABLES or not _edit_enabled():
        return None, _page("編集できません", "<p>このテーブルは編集できません。</p>", 403)
    cols = await _columns(conn, table)
    pk = _pk_of(cols)
    if pk is None or _hidden(pk):
        return None, _page("編集できません", "<p>主キーが複合、または伏せ列のテーブルは編集できません。</p>", 403)
    return (cols, pk), None


@router.get("/admin/db/{table}/edit")
async def db_edit_form(request: Request, table: str):
    if not _is_admin(request):
        return _deny(request)
    pkval = request.query_params.get("pk", "")
    request.state.ret = request.query_params.get("ret", "")
    conn = await _get_conn()
    async with _lock:
        ctx, err = await _editable_ctx(conn, table)
        if err:
            return err
        _, pk = ctx
        cols, row = await _load(conn, table, pk, pkval)
    if row is None:
        return _page("見つかりません", "<p>その行はありません。</p>", 404)
    return _page(f"{table} 編集", _form(table, cols, row, pk, request,
                                      notice=request.query_params.get("saved") and "保存しました。" or ""))


def _throttle_key(request: Request) -> str:
    return str(request.session.get("staff_id") or request.session.get("member_id") or _client_ip(request))


@router.post("/admin/db/{table}/edit")
async def db_edit_apply(request: Request, table: str):
    if not _is_admin(request):
        return _deny(request)
    form = await request.form()
    sent = str(form.get("csrf", ""))
    if not secrets.compare_digest(sent, request.session.get("admin_db_csrf", "") or "x"):
        return _page("エラー", "<div class='err'>セッションが切れたか、不正な送信です。画面を開き直してください。</div>", 403)
    # パスワード再入力(総当たり対策つき)
    key, now = _throttle_key(request), time.time()
    recent = [t for t in _fails.get(key, []) if now - t < FAIL_WINDOW]
    _fails[key] = recent
    if len(recent) >= MAX_FAILS:
        return _page("しばらくお待ちください", "<div class='err'>パスワードの入力に何度も失敗しました。10分ほどあけてからやり直してください。</div>", 429)
    if not await _verify_pw(request, str(form.get("admin_pw", ""))):
        _fails[key] = recent + [now]
        return _page("パスワードが違います", "<div class='err'>パスワードが違うため、何も変更していません。戻ってやり直してください。</div>", 403)
    _fails.pop(key, None)

    pkval = str(form.get("pk", ""))
    request.state.ret = str(form.get("ret", ""))
    conn = await _get_conn()
    async with _lock:
        ctx, err = await _editable_ctx(conn, table)
        if err:
            return err
        _, pk = ctx
        cols, row = await _load(conn, table, pk, pkval)
        if row is None:
            return _page("見つかりません", "<p>その行はありません。</p>", 404)
        changes, error = [], ""
        for c in cols:
            n = c["name"]
            if n == pk or _fixed(c, row[n]):
                continue
            to_null = f"n_{n}" in form
            if f"f_{n}" not in form and not to_null:
                continue
            if f"o_{n}" not in form:
                error = "画面が古いか、不正な送信です。開き直してください。"
                break
            orig_null = str(form.get(f"on_{n}", "0")) == "1"
            orig = str(form.get(f"o_{n}", ""))
            raw = str(form.get(f"f_{n}", orig))
            if to_null and raw != orig:
                error = f"{n}: 「NULLにする」と値の入力が両方あります。どちらかにしてください。"
                break
            changed = (not orig_null) if to_null else ((raw != "") if orig_null else (raw != orig))
            if not changed:
                continue
            cur = row[n]
            same = (cur is None) if orig_null else (cur is not None and str(cur) == orig)
            if not same:
                error = f"{n} は、この画面を開いたあとに他で更新されています。画面を開き直してください(何も変更していません)。"
                break
            if to_null:
                if c["notnull"]:
                    error = f"{n} は NOT NULL です。"
                    break
                new = None
            else:
                try:
                    new = _coerce(c, raw)
                except (ValueError, OverflowError):
                    error = f"{n} は {c['type']} の値にしてください。"
                    break
            if new == cur and type(new) is type(cur):
                continue
            changes.append((n, cur, new))
        if error or not changes:
            return _page(f"{table} 編集", _form(table, cols, row, pk, request, error=error or "変更がありませんでした。"), 400)
        try:
            await conn.execute(AUDIT_DDL)
            sets = ", ".join(f"{_q(n)} = ?" for n, _, _ in changes)
            cur = await conn.execute(f"UPDATE {_q(table)} SET {sets} WHERE {_q(pk)} = ?",
                                     [new for _, _, new in changes] + [pkval])
            n_rows = cur.rowcount
            await cur.close()
            if n_rows != 1:
                await conn.rollback()
                return _page("エラー", "<div class='err'>対象が1行ではなかったため中止しました。何も変更していません。</div>", 409)
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            who = (request.session.get("staff_name") or "", str(request.session.get("member_id") or ""),
                   str(_client_ip(request)))
            for n, old, new in changes:
                await conn.execute(
                    "INSERT INTO admin_audit_log (ts, staff_name, member_id, ip, tbl, pk, col, old_value, new_value) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    [ts, *who, table, pkval, n, None if old is None else str(old), None if new is None else str(new)])
            await conn.commit()
        except Exception as ex:
            try:
                await conn.rollback()
            except Exception:
                pass
            cols, row = await _load(conn, table, pk, pkval)
            return _page(f"{table} 編集", _form(table, cols, row, pk, request, error=f"保存に失敗しました(何も変更していません): {ex}"), 400)
    return HTMLResponse(status_code=303, headers={**SEC_HEADERS, "Location": f"/admin/db/{quote(table)}/edit?pk={quote(pkval)}&saved=1"
                                        + (f"&ret={quote(_clean_ret(request.state.ret))}" if _clean_ret(request.state.ret) else "")})


# ---------------- まとめて削除 ----------------
async def _delete_ctx(conn, table):
    """削除できるテーブルか調べて (cols, shown, dk) を返す。dk = 行を特定する列(伏せ列の主キーのときは rowid)。"""
    if table not in await _tables(conn) or table in READONLY_TABLES or table in _delete_blocked() or not _delete_enabled():
        return None, _page("削除できません", "<p>このテーブルは削除できません。</p>", 403)
    cols = await _columns(conn, table)
    pk = _pk_of(cols)
    if pk is None:
        return None, _page("削除できません", "<p>主キーが複合のテーブルは削除できません。</p>", 403)
    shown = [c["name"] for c in cols if not _hidden(c["name"])]
    return (cols, shown, pk if not _hidden(pk) else "rowid"), None


async def _fetch_by_keys(conn, table, shown, dk, keys):
    """keys の行を (表示列..., 行の鍵) のタプルで返す。"""
    sel = ", ".join(_q(n) for n in shown) if shown else "1"
    out = []
    for i in range(0, len(keys), 200):
        ch = keys[i:i + 200]
        cur = await conn.execute(
            f"SELECT {sel}, {_q(dk)} AS __pk FROM {_q(table)} WHERE {_q(dk)} IN ({','.join('?' * len(ch))})", ch)
        try:
            out += [tuple(r) for r in await cur.fetchall()]
        finally:
            await cur.close()
    return out


async def _filter_keys(conn, table, dk, fcol, fval, limit):
    cur = await conn.execute(f"SELECT {_q(dk)} FROM {_q(table)} WHERE {_q(fcol)} = ? LIMIT {int(limit) + 1}", [fval])
    try:
        return [r[0] for r in await cur.fetchall()]
    finally:
        await cur.close()


def _protected(table, shown, rows, request) -> str:
    """消してはいけない行が含まれていれば理由を返す(なければ空文字)。
    ・role が admin の行(管理者アカウント)  ・users テーブルでは、いまログインしている自分自身"""
    if "role" in shown:
        i = shown.index("role")
        if any(str(r[i] or "").strip().lower() == "admin" for r in rows):
            return "管理者(role = admin)の行が含まれているため、削除できません。選択から外してください。"
    if table == "users":
        me = str(request.session.get("staff_id") or "")
        if me and "id" in shown and any(str(r[shown.index("id")]) == me for r in rows):
            return "いまログインしている自分自身の行が含まれているため、削除できません。"
    return ""


def _delete_err(table, msg, status=400):
    return _page("削除できません", f"<h1>削除できません</h1><div class='err'>{_e(msg)}</div><a href='/admin/db/{quote(table)}'>戻る</a>", status)


def _delete_preview(table, shown, sample, total, mode, keys, fcol, fval, request):
    head = "".join(f"<th>{_e(n)}</th>" for n in shown)
    body = "".join("<tr>" + "".join(_cell(v) for v in r[:-1]) + "</tr>" for r in sample)
    more = f"<p>ほか {total - len(sample)} 件(一覧は先頭{PREVIEW_ROWS}件のみ表示)</p>" if total > len(sample) else ""
    if mode == "filter":
        count = f"{total}件" if total <= MAX_DELETE_FILTER else f"{MAX_DELETE_FILTER}件超"
        target = f"<code>{_e(fcol)}</code> が <code>{_e(fval)}</code> の行すべて"
        hidden = (f"<input type='hidden' name='col' value='{_e(fcol)}'><input type='hidden' name='val' value='{_e(fval)}'>"
                  f"<input type='hidden' name='expect' value='{total}'>")
    else:
        count, target = f"{total}件", "選択した行"
        hidden = "".join(f"<input type='hidden' name='pk' value='{_e(k)}'>" for k in keys)
    return _page(f"{table} 削除の確認", (
        f"<h1>{_e(table)} から {_e(count)} 削除します</h1>"
        f"<div class='warn'>対象: {target}。<b>削除した行は元に戻せません。</b>(伏せ列を除く中身は削除記録に残ります)</div>"
        f"{_app_note(table)}"
        f"<div class='wrap'><table><tr>{head}</tr>{body}</table></div>{more}"
        f"<form method='post' action='/admin/db/{quote(table)}/delete' autocomplete='off'>"
        f"<input type='hidden' name='csrf' value='{_e(_csrf(request))}'><input type='hidden' name='step' value='do'>"
        f"<input type='hidden' name='mode' value='{_e(mode)}'>{hidden}"
        f"<label>あなたのパスワード <small>(削除の確認)</small></label>"
        f"<input type='password' name='admin_pw' autocomplete='current-password' required>"
        f"<button class='del'>{_e(count)} 削除する</button> <a href='/admin/db/{quote(table)}'>やめる</a></form>"))


@router.post("/admin/db/{table}/delete")
async def db_delete(request: Request, table: str):
    if not _is_admin(request):
        return _deny(request)
    form = await request.form()
    sent = str(form.get("csrf", ""))
    if not secrets.compare_digest(sent, request.session.get("admin_db_csrf", "") or "x"):
        return _page("エラー", "<div class='err'>セッションが切れたか、不正な送信です。画面を開き直してください。</div>", 403)
    mode = "filter" if str(form.get("mode", "")) == "filter" else "selected"
    step = "do" if str(form.get("step", "")) == "do" else "preview"

    if step == "do":                       # パスワード再入力(総当たり対策つき。書き換えと同じ仕組み)
        key, now = _throttle_key(request), time.time()
        recent = [t for t in _fails.get(key, []) if now - t < FAIL_WINDOW]
        _fails[key] = recent
        if len(recent) >= MAX_FAILS:
            return _page("しばらくお待ちください", "<div class='err'>パスワードの入力に何度も失敗しました。10分ほどあけてからやり直してください。</div>", 429)
        if not await _verify_pw(request, str(form.get("admin_pw", ""))):
            _fails[key] = recent + [now]
            return _page("パスワードが違います", "<div class='err'>パスワードが違うため、何も削除していません。戻ってやり直してください。</div>", 403)
        _fails.pop(key, None)

    conn = await _get_conn()
    async with _lock:
        ctx, err = await _delete_ctx(conn, table)
        if err:
            return err
        _, shown, dk = ctx
        fcol = fval = ""
        if mode == "filter":
            fcol, fval = str(form.get("col", "")), str(form.get("val", ""))
            if fcol not in shown or fval == "":
                return _delete_err(table, "絞り込み条件が正しくありません。")
            keys = await _filter_keys(conn, table, dk, fcol, fval, MAX_DELETE_FILTER)
            if len(keys) > MAX_DELETE_FILTER:
                return _delete_err(table, f"対象が{MAX_DELETE_FILTER}件を超えています。条件を絞るか、数回に分けてください。")
            if step == "do" and str(len(keys)) != str(form.get("expect", "")):
                return _delete_err(table, "確認画面のあとに対象の件数が変わりました。何も削除していません。もう一度、確認からやり直してください。", 409)
        else:
            keys = list(dict.fromkeys(str(x) for x in form.getlist("pk")))
            if not keys:
                return _delete_err(table, "行が選択されていません。")
            if len(keys) > MAX_DELETE_SELECTED:
                return _delete_err(table, f"一度に削除できるのは{MAX_DELETE_SELECTED}件までです。")
        if not keys:
            return _delete_err(table, "対象の行がありません。")

        if step != "do":
            rows_all = await _fetch_by_keys(conn, table, shown, dk, keys)
            if not rows_all:
                return _delete_err(table, "対象の行が見つかりません(すでに削除されています)。", 404)
            bad = _protected(table, shown, rows_all, request)
            if bad:
                return _delete_err(table, bad, 403)
            return _delete_preview(table, shown, rows_all[:PREVIEW_ROWS], len(keys), mode, keys, fcol, fval, request)

        found = await _fetch_by_keys(conn, table, shown, dk, keys)
        if not found:
            return _delete_err(table, "対象の行が見つかりません(すでに削除されています)。", 404)
        bad = _protected(table, shown, found, request)
        if bad:
            return _delete_err(table, bad, 403)
        try:
            await conn.execute(DELETE_LOG_DDL)
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            who = (request.session.get("staff_name") or "", str(request.session.get("member_id") or ""), str(_client_ip(request)))
            for r in found:
                snap = {n: (f"<BLOB {len(v)}B>" if isinstance(v, (bytes, bytearray)) else v) for n, v in zip(shown, r[:-1])}
                await conn.execute(
                    "INSERT INTO admin_delete_log (ts, staff_name, member_id, ip, tbl, pk, row_json) VALUES (?,?,?,?,?,?,?)",
                    [ts, *who, table, str(r[-1]), json.dumps(snap, ensure_ascii=False, default=str)])
            pks, total = [r[-1] for r in found], 0
            for i in range(0, len(pks), 200):
                ch = pks[i:i + 200]
                cur = await conn.execute(f"DELETE FROM {_q(table)} WHERE {_q(dk)} IN ({','.join('?' * len(ch))})", ch)
                total += cur.rowcount
                await cur.close()
            if total != len(found):
                await conn.rollback()
                return _delete_err(table, "削除された件数が対象と一致しなかったため中止しました。何も削除していません。", 409)
            await conn.commit()
        except Exception as ex:
            try:
                await conn.rollback()
            except Exception:
                pass
            return _delete_err(table, f"削除に失敗しました(何も削除していません): {ex}", 400)
    return HTMLResponse(status_code=303, headers={**SEC_HEADERS, "Location": f"/admin/db/{quote(table)}?deleted={total}"})
