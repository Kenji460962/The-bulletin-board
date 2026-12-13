from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, HTMLResponse, RedirectResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from starlette.concurrency import run_in_threadpool
from datetime import datetime, timedelta, timezone
from typing import Optional
import json
import html
import os
import hashlib
import hmac
import uuid
import time
import re
import asyncio
import random
from collections import deque
from urllib.parse import urlparse, parse_qsl, urlencode, quote
import httpx
import boto3
import psutil
import secrets
import ipaddress
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv
load_dotenv()

from markupsafe import Markup, escape
import io
import shutil
import struct
from PIL import Image, ImageOps
import sysmon           # 管理画面のサーバー状態(CPU・メモリ・ストレージ・温度)。要求時だけ /proc を読む軽量版
import flood_guard      # 書き込みの行動・内容の監視(連投・コピペ・AI連投・WebSocket接続数)
import security_guard   # DoS・画像砲対策(巨大リクエスト拒否 / IP別レート制限 / 安全な画像オープン)
from http_limit import HttpConcurrencyLimit   # 処理中のHTTP数の制限(WebSocketは数えない。待たせてから503)
import uvicorn
import redis.asyncio as aioredis
import aiosqlite


import points_service
import casino_service
import casino_games
import game_service
import battle_games



app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)   # 全ルート一覧(/docs, /openapi.json)を外部に見せない



templates = Jinja2Templates(directory="templates")
templates.env.auto_reload = False
# game_ui.css / game_turn.js を {% include %} でページに埋め込むため、static/ も探す(置き場所は static/ のまま)
from jinja2 import ChoiceLoader, FileSystemLoader
templates.env.loader = ChoiceLoader([FileSystemLoader("templates"), FileSystemLoader("static")])

# =========================
# 画像置き場(SATA SSD / S3互換)の点検と空き容量の見張り
# =========================
async def _verify_object_storage():
    """起動時にS3互換(MinIO等)またはR2へ接続できるか確認する。"""
    endpoint = os.environ.get('R2_ENDPOINT')
    if not endpoint:
        print('[storage] R2_ENDPOINT が未設定です。画像投稿・アバター・アーカイブは動作しません。')
        return
    try:
        await run_in_threadpool(s3_client.head_bucket, Bucket=R2_BUCKET_NAME)
        print(f'[storage] オブジェクトストレージへの接続確認完了: バケット "{R2_BUCKET_NAME}" ({endpoint})')
    except Exception as e:
        print(f'[storage] オブジェクトストレージの確認でエラー: {e} '
              f'(MinIO等の起動、バケット名 "{R2_BUCKET_NAME}"、S3_ADDRESSING_STYLE=path などを確認してください)')
    if not R2_PUBLIC_URL:
        print('[storage] R2_PUBLIC_URL が未設定です。クライアントから画像を表示するためのURLを設定してください。')


MEDIA_WATCH_PATH = os.environ.get('MEDIA_WATCH_PATH', '')   # SATA SSDのマウント先(例: /mnt/sata_ssd または /srv/minio_data)
MEDIA_MIN_FREE_GB = float(os.environ.get('MEDIA_MIN_FREE_GB', '10.0'))
_storage_watch_task = None


async def _storage_watch_loop():
    """SATA SSD(128GB)が画像やアーカイブで枯渇しないよう、30分ごとに空き容量を監視してログに警告を出す。"""
    if not MEDIA_WATCH_PATH:
        return
    while True:
        try:
            du = await run_in_threadpool(shutil.disk_usage, MEDIA_WATCH_PATH)
            free_gb = du.free / (1024 ** 3)
            total_gb = du.total / (1024 ** 3)
            used_pct = (du.used / du.total * 100) if du.total else 0.0
            if free_gb < MEDIA_MIN_FREE_GB:
                print(f'[storage-warning] SATA SSDの空き容量が逼迫しています: 残り {free_gb:.1f}GB / 全体 {total_gb:.0f}GB '
                      f'(使用率 {used_pct:.0f}%)。古い画像のアーカイブやディスク整理を検討してください。')
        except Exception as e:
            print(f'[storage] 空き容量チェックエラー: {e}')
        await asyncio.sleep(1800)


# =========================
# 複数worker間でのリアルタイム配信共有(Redis Pub/Sub)
# =========================
# ConnectionManager/DMConnectionManagerが持つWebSocket接続は各workerプロセスの
# メモリ上にしか存在しない。そのため「投稿を受け付けたworker」と「閲覧者が
# 繋がっているworker」が別プロセスだと、素の状態ではリアルタイム配信が届かない。
# これを解決するため、実際の配信はRedisのPub/Subを経由して全workerに伝播させる。
# REDIS_URLが未設定/接続不可の場合は、単一worker構成のときと同じく
# 「自プロセス内の接続にのみ配信」にフォールバックする(動作は継続するが、
# 複数worker構成では配信が届かない閲覧者が出ることに注意)。
# 1workerではRedis Pub/Subは不要なので、REDIS_URLを設定したときだけ有効にする(メモリ・CPU節約)。
REDIS_URL = os.environ.get('REDIS_URL', '')
REALTIME_CHANNEL = 'bbs:realtime'
redis_client = None
_redis_listener_task = None
_cache_cleanup_task = None

# =========================
# AdGem Offer Wall 連携
# =========================
# ADGEM_APP_ID          : AdGemダッシュボード > Properties & Apps で発行される、
#                          talk-ch.com用のProperty/App ID。
# ADGEM_POSTBACK_SECRET_KEY : AdGemダッシュボードでPostback Keyを発行した際に
#                          表示される値(発行時に一度しか表示されないので必ず控える)。
#                          postback(サーバー間通知)のverifierパラメータの検証に使う。
# ADGEM_WHITELIST_IPS   : AdGemのpostback送信元IPをカンマ区切りで指定(任意・推奨)。
#                          未設定の場合はIP制限を行わず、verifier検証のみで防御する。
# ADGEM_POINTS_MULTIPLIER : postbackの{amount}(AdGem側の仮想通貨量)を
#                          talk-chポイントへ変換する倍率。既定は等倍(1pt=1amount)。
ADGEM_APP_ID = os.environ.get('ADGEM_APP_ID', '')
ADGEM_POSTBACK_SECRET_KEY = os.environ.get('ADGEM_POSTBACK_SECRET_KEY', '')
ADGEM_WHITELIST_IPS = {ip.strip() for ip in os.environ.get('ADGEM_WHITELIST_IPS', '').split(',') if ip.strip()}
ADGEM_POINTS_MULTIPLIER = float(os.environ.get('ADGEM_POINTS_MULTIPLIER', '1'))


# ---------------------------------------------------------------------
# 共有 non-blocking HTTP クライアント
# ---------------------------------------------------------------------
# D1 / proxycheck / Supabase への呼び出しはすべてこのクライアントに集約して
# 接続(TCP+TLS)を使い回す。旧実装は httpx.post/get をその都度呼んでいたため
# 毎回ハンドシェイクが発生し、さらに run_in_threadpool 経由で anyio の
# スレッド上限(既定40)を消費していた。スレッドが枯渇するとイベントループが
# 実質停止し、リバースプロキシのタイムアウトで 504 が返る原因になっていた。
_http_client: httpx.AsyncClient | None = None

D1_QUERY_TIMEOUT = httpx.Timeout(6.0, connect=3.0)   # D1 REST 用の明示タイムアウト(リトライ込みでもnginxの30s以内に収める)
D1_MAX_RETRIES = 1                                   # 読み取りクエリの再試行回数(最悪2回×6s=12sで打ち切る)
D1_SLOW_QUERY_MS = float(os.environ.get('SLOW_QUERY_MS', '100'))   # 低速クエリ警告の閾値(ms)。環境変数 SLOW_QUERY_MS で変更可
_d1_slow_query_total = 0                             # D1の遅いクエリ件数(今は表示先なし。必要ならログや管理画面で使う)

# ---------------------------------------------------------------------
# アクセス解析(page_views)書き込みキュー
# ---------------------------------------------------------------------
# 旧実装はリクエストごとに asyncio.to_thread で新規スレッドを生成していた。
# bot 等の連打でスレッド枠が枯渇し、本来のユーザー応答が順番待ちになる。
# 有界キュー + 専用ライター1本に変え、あふれたら記録を捨てる(応答を優先)。
PV_QUEUE_MAXSIZE = 1000
_pv_queue: asyncio.Queue = asyncio.Queue(maxsize=PV_QUEUE_MAXSIZE)
_pv_writer_task = None


async def _ensure_adgem_schema():
    """AdGem連携に必要なカラム/テーブルを起動時に用意する(冪等)。

    usersへのALTER TABLEは、カラムが既に存在する場合にエラーになるが、
    それは「前回起動時に追加済み」という意味なので無視してよい。
    """
    conn = await _get_db_conn()
    for ddl in (
        "ALTER TABLE users ADD COLUMN points INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE users ADD COLUMN adgem_player_id TEXT",
    ):
        try:
            await conn.execute(ddl)
        except Exception:
            pass
    # adgem_player_id は「ユーザーごとに1つ」を保証する(NULL同士の重複は許容)。
    await conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_adgem_player_id "
        "ON users(adgem_player_id) WHERE adgem_player_id IS NOT NULL"
    )
    # request_id にUNIQUE制約を張ることで、AdGemからのpostback再送(最大31回リトライされる)
    # を受け取ってもポイントを二重に付与しないようにする(不正防止の要)。
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS adgem_conversions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id TEXT NOT NULL UNIQUE,
            transaction_id TEXT,
            player_id TEXT NOT NULL,
            user_id INTEGER,
            offer_id TEXT,
            amount INTEGER NOT NULL,
            points_awarded INTEGER NOT NULL,
            ip_address TEXT,
            raw_query TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)
    # request_id(postback単位のID)に加え、transaction_id(会員ごとに1回しか
    # 消化できないはずの取引ID)にも一意性を持たせる。万一AdGem側が同じ取引を
    # 別のrequest_idで再送してきても、これで二重付与を止められる。
    await conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_adgem_conversions_transaction_id "
        "ON adgem_conversions(transaction_id) WHERE transaction_id IS NOT NULL AND transaction_id != ''"
    )
    await conn.commit()


async def _redis_listener():
    """全workerで常駐し、他workerがpublishしたイベントを受け取って
    自プロセス内のWebSocket接続にだけ配信する(=各プロセスが自分の担当分だけ配る)。

    旧実装は CancelledError しか捕捉していなかったため、Redisの瞬断で
    このタスクが黙って死ぬと以降リアルタイム配信が二度と復活しなかった。
    例外時は指数バックオフで購読を張り直す。"""
    backoff = 1.0
    while True:
        try:
            pubsub = redis_client.pubsub()
            await pubsub.subscribe(REALTIME_CHANNEL)
            backoff = 1.0  # 購読に成功したらバックオフを戻す
            async for message in pubsub.listen():
                if message.get('type') != 'message':
                    continue
                try:
                    data = json.loads(message['data'])
                except Exception:
                    continue
                kind = data.get('kind')
                try:
                    if kind == 'thread_reply':
                        await manager.broadcast_local(data['thread_id'], data['reply'])
                    elif kind == 'thread_event':
                        await manager.broadcast_event(data['thread_id'], data['payload'])
                    elif kind == 'dm_message':
                        await dm_manager.send_to_user_local(data['user_id'], data['payload'])
                    elif kind == 'game_chat':
                        await game_service.game_chat_manager.broadcast_local(data['key'], data['payload'])
                except Exception as e:
                    print(f"Redisリアルタイム配信の処理エラー: {e}")
        except asyncio.CancelledError:
            # シャットダウン要求。ここは静かに抜ける。
            raise
        except Exception as e:
            print(f"Redis受信ループ異常({e}) — {backoff:.0f}秒後に再接続します。")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)


async def _ensure_dm_image_schema():
    """DM添付画像と返信機能に必要なカラムを起動時に用意する(冪等)。"""
    conn = await _get_db_conn()
    try:
        cur = await conn.execute("PRAGMA table_info(dm_messages)")
        cols = [r[1] for r in await cur.fetchall()]
        await cur.close()
        if cols and 'image_key' not in cols:
            await conn.execute("ALTER TABLE dm_messages ADD COLUMN image_key TEXT")
            cols.append('image_key')
        if cols and 'reply_to_id' not in cols:
            await conn.execute("ALTER TABLE dm_messages ADD COLUMN reply_to_id INTEGER")
        await conn.commit()
    except Exception as e:
        print(f"dm_messagesスキーマ更新エラー: {e}")


async def _ensure_dm_image_guard_schema():
    """DM画像の送信回数の記録(dm_image_uploads)と、管理者用の緊急スイッチ(admin_switches)を用意する(冪等)。
    どちらも新規テーブルで、既存テーブルには触れない。時刻はすべてUTC(datetime('now'))。"""
    conn = await _get_db_conn()
    try:
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS dm_image_uploads ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, member_id INTEGER NOT NULL, "
            "created_at TEXT NOT NULL DEFAULT (datetime('now')))"
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_dm_image_uploads_member ON dm_image_uploads(member_id, created_at)"
        )
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS admin_switches ("
            "switch_key TEXT PRIMARY KEY, is_on INTEGER NOT NULL DEFAULT 0, reason TEXT, "
            "updated_by TEXT, updated_at TEXT DEFAULT (datetime('now')))"
        )
        await conn.commit()
    except Exception as e:
        print(f"DM画像制限スキーマ準備エラー: {e}")


async def _ensure_ban_schema():
    """強力BAN用に banned_tokens テーブルと replies.visitor_token 列を用意する(冪等)。"""
    conn = await _get_db_conn()
    try:
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS banned_tokens ("
            "token TEXT PRIMARY KEY, reason TEXT, banned_at TEXT)"
        )
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS banned_fps ("
            "fp TEXT PRIMARY KEY, reason TEXT, banned_at TEXT)"
        )
        # IP + 端末特徴のペア単位のBAN(IP全体を塞がず、その人の端末だけを狙う)
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS banned_devices ("
            "ip_key TEXT NOT NULL, device_hash TEXT NOT NULL, reason TEXT, banned_at TEXT, "
            "PRIMARY KEY (ip_key, device_hash))"
        )
        # サイレントBAN(本人には通知せず、書き込みは保存・配信しない)
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS shadow_bans ("
            "shadow_key TEXT PRIMARY KEY, reason TEXT, banned_at TEXT, expires_at TEXT)"
        )
        # 管理ダッシュボード: 治安維持部からの推薦(BAN・削除・サイレントBAN)と、非表示にしたレスの退避先
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS mod_proposals ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL, target_type TEXT NOT NULL, "
            "target_id TEXT NOT NULL, days INTEGER, note TEXT, report_id INTEGER, "
            "proposed_by TEXT, status TEXT NOT NULL DEFAULT 'pending', "
            "created_at TEXT DEFAULT (datetime('now')), decided_by TEXT, decided_at TEXT, decision_note TEXT)"
        )
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_mod_proposals_status ON mod_proposals(status)")
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS hidden_replies ("
            "reply_id INTEGER PRIMARY KEY, author TEXT, content TEXT, user_id TEXT, is_admin INTEGER, "
            "image_url TEXT, hidden_by TEXT, hidden_at TEXT DEFAULT (datetime('now')))"
        )
        cur = await conn.execute("PRAGMA table_info(shadow_bans)")
        scols = [r[1] for r in await cur.fetchall()]
        await cur.close()
        if scols and 'expires_at' not in scols:
            await conn.execute("ALTER TABLE shadow_bans ADD COLUMN expires_at TEXT")
        # 登録時の端末情報(同じ端末からの量産登録を数える・あとから追うため)と、試用期間の判定に使う索引
        # 在室(active_users)に直近のIPを持たせる(管理画面の閲覧用)。テーブルがあって列が無いときだけ追加する
        global ACTIVE_USERS_HAS_IP
        cur = await conn.execute("PRAGMA table_info(active_users)")
        acols = [r[1] for r in await cur.fetchall()]
        await cur.close()
        if acols and 'ip' not in acols:
            try:
                await conn.execute("ALTER TABLE active_users ADD COLUMN ip TEXT")
                acols.append('ip')
            except Exception as e:
                print(f"active_users.ip 追加エラー: {e}")
        ACTIVE_USERS_HAS_IP = 'ip' in acols
        for ddl in (
            "ALTER TABLE users ADD COLUMN reg_ip TEXT",
            "ALTER TABLE users ADD COLUMN reg_token TEXT",
            "ALTER TABLE users ADD COLUMN reg_dev TEXT",
            "CREATE INDEX IF NOT EXISTS idx_users_reg_token ON users(reg_token)",
            "CREATE INDEX IF NOT EXISTS idx_users_reg_dev ON users(reg_dev)",
            "CREATE INDEX IF NOT EXISTS idx_users_reg_ip ON users(reg_ip)",
            "CREATE INDEX IF NOT EXISTS idx_replies_poster ON replies(poster_public_id)",
            "CREATE INDEX IF NOT EXISTS idx_replies_vtoken ON replies(visitor_token)",
            "CREATE INDEX IF NOT EXISTS idx_replies_vdev ON replies(visitor_dev)",
            # --- 表示速度用の索引(トップ/スレ表示の COUNT・MAX・並び替えが全件走査にならないように) ---
            "CREATE INDEX IF NOT EXISTS idx_replies_thread_id ON replies(thread_id, id)",
            "CREATE INDEX IF NOT EXISTS idx_replies_thread_date ON replies(thread_id, date)",
            "CREATE INDEX IF NOT EXISTS idx_threads_user ON threads(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_active_users_loc ON active_users(location, last_seen)",
        ):
            try:
                await conn.execute(ddl)
            except Exception:
                pass   # ALTERは「追加済み」のとき失敗するので無視してよい
        cur = await conn.execute("PRAGMA table_info(replies)")
        cols = [r[1] for r in await cur.fetchall()]
        await cur.close()
        if cols and 'visitor_token' not in cols:
            await conn.execute("ALTER TABLE replies ADD COLUMN visitor_token TEXT")
        if cols and 'visitor_dev' not in cols:
            await conn.execute("ALTER TABLE replies ADD COLUMN visitor_dev TEXT")
        if cols and 'device_hash' not in cols:
            await conn.execute("ALTER TABLE replies ADD COLUMN device_hash TEXT")
        if cols and 'fp' not in cols:
            await conn.execute("ALTER TABLE replies ADD COLUMN fp TEXT")
        await conn.commit()
    except Exception as e:
        print(f"BANスキーマ準備エラー: {e}")


@app.on_event("startup")
async def _startup_redis():
    global redis_client, _redis_listener_task, _cache_cleanup_task
    global _http_client, _pv_writer_task, _db_maint_task
    # 共有HTTPクライアントは「動いているイベントループ」の中で生成する必要がある。
    # ここで1度だけ作ることで、以降すべてのD1/proxycheck呼び出しが
    # 接続プールとキープアライブを再利用できるようになる。
    _http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=5.0),
        # 外部APIへの接続を再利用し、I/O待ちが重なったときの接続待ちを減らす。
        limits=httpx.Limits(max_connections=60, max_keepalive_connections=20,
                            keepalive_expiry=30.0),
    )
    _prime_psutil_cpu()
    # StarletteのブロッキングI/O用スレッドプールを少しだけ拡張。
    # i3-9100のCPUを使い切らないよう、既定40から48に抑えて増やす。
    try:
        import anyio
        anyio.to_thread.current_default_thread_limiter().total_tokens = 48
    except Exception as e:
        print(f"スレッド上限の設定に失敗(既定のまま動きます): {e}")

    # ローカル SQLite(aiosqlite)コネクションを起動時に一度だけ確立する。
    # イベントループ稼働中に開く必要があるため、この起動フック内で生成する。
    await _get_db_conn()
    await _ensure_adgem_schema()
    await _ensure_dm_image_schema()
    await _ensure_dm_image_guard_schema()
    await _ensure_ban_schema()
    await game_service.ensure_schemas()
    await _ensure_group_schema()
    await _ensure_favorites_schema()
    await points_service.ensure_schema()
    await _ensure_login_bonus_schema()
    await _ensure_season_schema()
    await _ensure_perf_indexes()
    await _ensure_reply_post_num()
    await _init_read_pool()

    # 起動時に作ったオブジェクト(テンプレート・ルート・モジュール)はGCの走査対象から外し、
    # 世代0の閾値を上げて小さなGCの頻度を下げる(リクエスト処理中のCPUを少し節約)。
    try:
        import gc
        gc.collect()
        gc.freeze()
        gc.set_threshold(20000, 20, 20)
    except Exception as e:
        print(f"GC調整に失敗(既定のまま動きます): {e}")

    if REDIS_URL:
        try:
            redis_client = aioredis.from_url(REDIS_URL, decode_responses=True)
            await redis_client.ping()
            _redis_listener_task = asyncio.create_task(_redis_listener())
            print(f"Redis接続OK ({REDIS_URL})。複数worker間のリアルタイム配信が有効です。")
        except Exception as e:
            redis_client = None
            print(f"Redis接続エラー: {e} — リアルタイム配信は自プロセス内のみに縮退します。"
                  f"複数worker構成ではリアルタイム配信が一部の閲覧者に届かなくなるため、"
                  f"Redisの起動状況を確認してください。")
    else:
        redis_client = None

    # レート制限・重複投稿判定・プロキシ判定などに使うメモリ上の辞書は、
    # エントリを削除する仕組みがないと稼働時間とアクセス数に比例して
    # 際限なく肥大化し、最終的にメモリ上限超過でプロセスが落ちる原因になる。
    # そのため定期的に古いエントリを掃除するバックグラウンドタスクを起動しておく。
    _cache_cleanup_task = asyncio.create_task(_cleanup_memory_caches_loop())
    # アクセス解析の書き込みは専用ライター1本に集約する(スレッドを増やさない)
    _pv_writer_task = asyncio.create_task(_pv_writer())
    # 古いアクセス解析データの削除(DBとWALの肥大・集計の遅延を防ぐ)
    _db_maint_task = asyncio.create_task(_db_maintenance_loop())
    # SATA SSD(オブジェクトストレージ)の接続確認と空き容量監視
    global _storage_watch_task
    await _verify_object_storage()
    _storage_watch_task = asyncio.create_task(_storage_watch_loop())


@app.on_event("shutdown")
async def _shutdown_redis():
    global redis_client, _redis_listener_task, _cache_cleanup_task
    global _http_client, _pv_writer_task, _db_conn, _storage_watch_task
    if _storage_watch_task:
        _storage_watch_task.cancel()
        try:
            await _storage_watch_task
        except (asyncio.CancelledError, Exception):
            pass
    await _close_read_pool()
    if _redis_listener_task:
        _redis_listener_task.cancel()
        try:
            await _redis_listener_task
        except (asyncio.CancelledError, Exception):
            pass
    if _cache_cleanup_task:
        _cache_cleanup_task.cancel()
        try:
            await _cache_cleanup_task
        except (asyncio.CancelledError, Exception):
            pass
    if _pv_writer_task:
        # キューに残っている分を書き切ってから止める(最大でも数秒)
        _pv_writer_task.cancel()
        try:
            await _pv_writer_task
        except (asyncio.CancelledError, Exception):
            pass
    if redis_client:
        try:
            await redis_client.close()
        except Exception:
            pass
    if _http_client:
        try:
            await _http_client.aclose()
        except Exception:
            pass
        _http_client = None
    if _db_conn:
        try:
            await _db_conn.close()
        except Exception:
            pass
        _db_conn = None


# =========================
# 自己紹介文などのURL自動リンク化フィルター
# =========================
# 既にDB側でエスケープ済みのテキストが渡ってきても二重エスケープにならないよう、
# このフィルターは「未エスケープの生テキスト」を受け取る前提で実装する。
# (プロフィール保存時のエスケープは行わず、表示時にここで一括してエスケープ＆リンク化する)
_URL_RE = re.compile(r'(https?://[^\s<>"\']+)')


def linkify(text: str) -> Markup:
    """テキストをHTMLエスケープした上で、URLだけを<a>タグに変換する。
    XSS対策として、text自体は必ずescape()を通してから組み立てる。
    """
    if not text:
        return Markup('')

    parts = []
    last_end = 0
    for m in _URL_RE.finditer(text):
        # URL以外の地の文はエスケープしてそのまま追加
        parts.append(escape(text[last_end:m.start()]))
        url = m.group(1)
        # 文末の句読点・括弧などをURLから除外する（よくある誤爆対策）
        trail = ''
        while url and url[-1] in '.,)>」』、。':
            trail = url[-1] + trail
            url = url[:-1]
        safe_url = escape(url)
        parts.append(Markup(
            f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer nofollow">{safe_url}</a>'
        ))
        parts.append(escape(trail))
        last_end = m.end()
    parts.append(escape(text[last_end:]))

    return Markup('').join(parts)


templates.env.filters['linkify'] = linkify


class NoCacheStaticFiles(StaticFiles):
    """CSS/JS は使う前に必ずサーバーへ確認させる(ファイル差し替えがすぐ反映される。変更なしなら 304 で再送なし)。
    画像など CSS/JS 以外は今までどおりキャッシュされる。"""
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if path.endswith((".css", ".js")):
            response.headers["Cache-Control"] = "no-cache"
        return response


if os.path.isdir("static"):
    app.mount("/static", NoCacheStaticFiles(directory="static"), name="static")

_WEAK_SECRET_KEYS = {'', 'super_secret_bbs_key_12345', 'change-me', 'changeme', 'secret'}
FLASK_SECRET_KEY = os.environ.get('FLASK_SECRET_KEY', '').strip()
if FLASK_SECRET_KEY in _WEAK_SECRET_KEYS or len(FLASK_SECRET_KEY) < 32:
    # 公開コードに載っている/短い鍵のままだと、誰でも管理者のセッションCookieを偽造できる。
    # 生成例: python -c "import secrets; print(secrets.token_urlsafe(48))"
    raise RuntimeError('FLASK_SECRET_KEY が未設定、または弱すぎます(32文字以上のランダムな値を環境変数に設定してください)。')


class _SitePresenceMiddleware:
    """どのページを開いている人も「サイトにいる人」として記録する(オンライン人数・一覧用)。
    SessionMiddleware より前に追加することで内側に入り、scope['session'] から会員情報を読める(DBアクセスなし)。
    実体は _site_presence_touch_scope(下で定義)。ページ本体の処理を遅くしないよう、メモリ上の更新だけを行う。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'http' and scope['method'] == 'GET':
            try:
                _site_presence_touch_scope(scope)
            except Exception as e:
                print(f"サイト在室の記録エラー: {e}")
        await self.app(scope, receive, send)


class _StaffSyncMiddleware:
    """ログイン中の人の役職を users.role と合わせ直し、運営メンバーの最終アクセスを記録する。
    役職はセッションcookieにも入っているため、これが無いと解任しても期限まで権限が残る。
    SessionMiddleware の内側で動かすこと。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'http':
            session = scope.get('session')
            if session and session.get('member_id'):
                try:
                    await _sync_staff_session(session)
                except Exception as e:
                    print(f"役職の同期エラー: {e}")
        await self.app(scope, receive, send)


app.add_middleware(_StaffSyncMiddleware)
app.add_middleware(_SitePresenceMiddleware)
# Secure属性: 本番はHTTPS(Cloudflare経由)なので既定で有効。http://localhost で試すときだけ SESSION_HTTPS_ONLY=0 にする。
app.add_middleware(
    SessionMiddleware, secret_key=FLASK_SECRET_KEY,
    same_site='lax', https_only=os.environ.get('SESSION_HTTPS_ONLY', '1') != '0',
    max_age=60 * 60 * 24 * 7,   # 14日 → 7日(盗まれたセッションの寿命を短くする)
)
# HTML/JSONレスポンスをgzip圧縮する。thread.html/index.htmlなど数十~100KB超の
# ページが多いため、転送量削減の効果が大きい(min_size未満は圧縮コストの方が
# 高くつくのでそのまま返す)。
# GZipMiddlewareは外した: 圧縮レベル9が1CPUには重く、Cloudflareがエッジで圧縮するため。



def _prime_psutil_cpu():
    """psutil.cpu_percent() は「初回呼び出しが基準点」になるため、起動時に
    一度だけ呼んでおく。旧実装は import 直後に呼んでいたが、それは
    ライブラリ読み込み直後のCPU使用率を測ってしまうため起動フックへ移した。"""
    try:
        psutil.cpu_percent(interval=None)
    except Exception:
        pass


RETRACTED_TEXT = '内容を送信取り消しされました。'


def _r2_key_from_url(url: str):
    """R2の公開URLからオブジェクトキーを取り出す(自分のR2のURLでなければ None)。"""
    if not url or not R2_PUBLIC_URL:
        return None
    prefix = R2_PUBLIC_URL.rstrip('/') + '/'
    return url[len(prefix):] if url.startswith(prefix) else None


async def _delete_r2_key(key):
    """取り消した投稿の画像をR2から削除する(失敗しても取り消し自体は成功させる)。"""
    if not key:
        return
    try:
        await run_in_threadpool(lambda: s3_client.delete_object(Bucket=R2_BUCKET_NAME, Key=key))
    except Exception as e:
        print(f"R2画像の削除エラー(key={key}): {e}")


class ConnectionManager:
    def __init__(self):
        self.active_connections: dict[int, list[WebSocket]] = {}
        # スレごとの在室情報: {thread_id: {websocket: 会員情報 or None(ゲスト)}}
        # WebSocketの接続/切断そのものから数えるので、人数はリアルタイムに増減する。
        # ※ 接続はこのプロセスのメモリ上にあるため、複数worker構成だとworkerごとの人数になる
        #   (現在は単一worker運用なので問題なし)。
        self.presence: dict[int, dict[WebSocket, Optional[dict]]] = {}

    async def connect(self, thread_id: int, websocket: WebSocket, member: Optional[dict] = None):  # member=在室情報(会員/ゲスト)
        await websocket.accept()
        self.active_connections.setdefault(thread_id, []).append(websocket)
        self.presence.setdefault(thread_id, {})[websocket] = member
        await self.broadcast_presence(thread_id)

    def disconnect(self, thread_id: int, websocket: WebSocket):
        conns = self.active_connections.get(thread_id)
        if conns and websocket in conns:
            conns.remove(websocket)
            if not conns:
                del self.active_connections[thread_id]
        room = self.presence.get(thread_id)
        if room is not None and websocket in room:
            del room[websocket]
            if not room:
                del self.presence[thread_id]
            else:
                # 退室を残りの人にも即時反映する
                try:
                    asyncio.get_running_loop().create_task(self.broadcast_presence(thread_id))
                except RuntimeError:
                    pass

    def presence_snapshot(self, thread_id: int) -> dict:
        """人数と在室メンバー一覧。同じ会員が複数タブで開いていても1人として数え、
        ログインしていない閲覧者は接続1本につきゲスト1人として数える。"""
        members: dict = {}
        guests: dict = {}
        for who in self.presence.get(thread_id, {}).values():
            if not who:
                continue
            if who.get('guest'):
                guests[who['id']] = who      # 同じゲストID(同じ回線)の複数タブは1人
            else:
                members[who['id']] = who     # 同じ会員の複数タブは1人
        listed = sorted(members.values(), key=lambda m: (m.get('username') or '').lower())
        guest_listed = sorted(guests.values(), key=lambda g: g.get('guest_id') or '')
        return {
            "type": "presence",
            "count": len(members) + len(guests),
            "guests": len(guests),
            "members": [
                {"username": m.get('username') or '', "public_id": m.get('public_id') or ''}
                for m in listed[:100]
            ],
            "guest_list": [
                {"name": g.get('username') or '名無しさん', "id": g.get('guest_id') or ''}
                for g in guest_listed[:100]
            ],
        }

    async def broadcast_presence(self, thread_id: int):
        conns = list(self.active_connections.get(thread_id, []))
        if not conns:
            return
        payload = self.presence_snapshot(thread_id)
        dead = []
        for ws in conns:
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(thread_id, ws)

    async def broadcast_local(self, thread_id: int, reply: dict):
        """同一プロセス内でこのthread_idに接続しているWebSocketにのみ配信する。
        複数worker構成では、各プロセスがRedis経由でこれを呼び合うことで
        プロセスをまたいだ配信を実現する（下のbroadcast()を参照）。"""
        conns = list(self.active_connections.get(thread_id, []))
        if not conns:
            return
        dead = []
        for ws in conns:
            try:
                await ws.send_json({"type": "new_reply", "reply": reply})
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(thread_id, ws)

    async def broadcast_event(self, thread_id: int, payload: dict):
        """このプロセス内でそのスレを見ている全員に、任意のイベント(送信取り消しなど)を配信する。"""
        conns = list(self.active_connections.get(thread_id, []))
        dead = []
        for ws in conns:
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(thread_id, ws)

    async def broadcast(self, thread_id: int, reply: dict):
        """全worker配下の接続に配信する。Redisが使えるときはpublishして
        全プロセスのリスナーにbroadcast_local()を呼ばせる。Redis未接続時は
        このプロセス内だけの配信にフォールバックする(単一worker構成と同じ挙動)。"""
        if redis_client is None:
            await self.broadcast_local(thread_id, reply)
            return
        try:
            await redis_client.publish(REALTIME_CHANNEL, json.dumps({
                "kind": "thread_reply", "thread_id": thread_id, "reply": reply
            }))
        except Exception as e:
            print(f"Redis publish エラー(thread broadcast): {e}")
            # Redis障害時でも、少なくとも自プロセス内の閲覧者には届ける
            await self.broadcast_local(thread_id, reply)


    async def broadcast_thread_event(self, thread_id: int, payload: dict):
        """レスの削除など「そのスレを見ている全員の画面に即反映したい」イベントを、全worker配下の接続に配信する。
        Redisが使えるときはpublishして全プロセスのリスナーに broadcast_event() を呼ばせ、
        使えないとき(単一worker構成)は自プロセス内だけに配信する。"""
        if redis_client is None:
            await self.broadcast_event(thread_id, payload)
            return
        try:
            await redis_client.publish(REALTIME_CHANNEL, json.dumps({
                "kind": "thread_event", "thread_id": thread_id, "payload": payload
            }))
        except Exception as e:
            print(f"Redis publish エラー(thread event): {e}")
            await self.broadcast_event(thread_id, payload)


manager = ConnectionManager()


THREAD_WS_IDLE_TIMEOUT = 70  # 秒。クライアントは約25秒ごとにpingを送る。無通信が続く接続は在室から外す


async def _thread_ws_identity(websocket: WebSocket) -> dict:
    """WebSocket接続の持ち主を判定する。
    ログイン中の会員 → 名前とIDを返す(オンライン一覧でプロフィールにリンクする)。
    未ログイン → ゲスト。掲示板の投稿と同じ「名無しさん + 日替わりID」で表示する。"""
    member_id = None
    try:
        member_id = websocket.session.get('member_id')
    except Exception as e:
        print(f"スレWSのセッション読み取りエラー: {e}")

    if member_id:
        username = None
        public_id = None
        try:
            username = websocket.session.get('member_username')
            public_id = websocket.session.get('member_public_id')
        except Exception:
            pass
        # DBで最新の名前・IDを取る。失敗しても「会員であること」は変えない
        # (以前はここで例外が出ると、ログイン中でもゲスト扱いになっていた)。
        try:
            rows = await execute_query(
                "SELECT username, public_id FROM users WHERE id = ?", [member_id]
            )
            if rows:
                username = rows[0].get('username') or username
                public_id = rows[0].get('public_id') or public_id
        except Exception as e:
            print(f"スレWSの会員情報取得エラー: {e}")
        return {'id': f"m:{member_id}", 'guest': False,
                'username': username or '(名前なし)', 'public_id': public_id or ''}

    ip = _ip_from_ws(websocket)
    guest_id = get_daily_user_id(ip) if ip else secrets.token_hex(3)
    token = None
    try:
        token = websocket.cookies.get('user_bbs_token')
    except Exception:
        pass
    return {'id': f"g:{guest_id}", 'guest': True, 'username': '名無しさん', 'guest_id': guest_id, 'token': token}


@app.websocket('/ws/thread/{thread_id}')
async def thread_ws(websocket: WebSocket, thread_id: int):
    # 同時接続数の上限(端末ごと・IPごと・サイト全体)。クライアントは接続に失敗すると間隔を空けて再接続する。
    _ws_ip = _ip_from_ws(websocket)
    _ws_tok = websocket.cookies.get('user_bbs_token')
    if not flood_guard.ws_acquire(_ws_ip, _ws_tok):
        await websocket.close(code=1013)
        return
    try:
        await _thread_ws_body(websocket, thread_id)
    finally:
        flood_guard.ws_release(_ws_ip, _ws_tok)


async def _thread_ws_body(websocket: WebSocket, thread_id: int):
    if await ws_is_banned(websocket):
        await websocket.close(code=1008)
        return
    who = await _thread_ws_identity(websocket)
    await manager.connect(thread_id, websocket, who)
    try:
        # 「サーバーはあなたをこう認識している」を本人にだけ知らせる(ログイン状態の食い違いの検出用)
        await websocket.send_json({"type": "hello", "member": not who['guest']})
    except Exception:
        pass
    try:
        while True:
            # クライアントは接続維持の確認用に定期的に 'ping' を送ってくる。
            # pongを返さないと、クライアント側が「死んだ接続」とみなして張り直す。
            # 一定時間まったく届かない接続(電波が切れたスマホ等)は、人数が実態より多く
            # 残らないよう切断扱いにする。
            msg = await asyncio.wait_for(websocket.receive_text(), timeout=THREAD_WS_IDLE_TIMEOUT)
            if msg == 'ping':
                await websocket.send_text('{"type":"pong"}')
    except asyncio.TimeoutError:
        manager.disconnect(thread_id, websocket)
        try:
            await websocket.close()
        except Exception:
            pass
    except WebSocketDisconnect:
        manager.disconnect(thread_id, websocket)
    except Exception:
        manager.disconnect(thread_id, websocket)


def json_resp(content, status_code: int = 200):
    return JSONResponse(content=content, status_code=status_code)


def text_resp(content, status_code: int = 200):
    return HTMLResponse(content=content, status_code=status_code)


# =========================
# 統一エラーページ
# 404などブラウザ遷移で見えるエラーは全てtemplates/error.htmlに集約する。
# (POST/fetch系のtext_respはクライアントが本文を読むので触らない)
# =========================
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.exceptions import RequestValidationError

_ERROR_TITLES = {
    400: ("リクエストが正しくありません", "お手数ですが、もう一度やり直してください。"),
    401: ("ログインが必要です", "このページを見るにはログインしてください。"),
    403: ("アクセスできません", "このページを表示する権限がありません。"),
    404: ("ページが見つかりません", "URLが間違っているか、ページが削除された可能性があります。"),
    405: ("この操作はできません", "許可されていないリクエストです。"),
    429: ("アクセスが集中しています", "しばらく待ってからもう一度お試しください。"),
    500: ("エラーが発生しました", "サーバー側で問題が起きました。時間をおいてお試しください。"),
    503: ("ただいま利用できません", "メンテナンス中か、一時的に混み合っています。"),
}


def error_page(message=None, status_code: int = 404, headers=None):
    title, default_msg = _ERROR_TITLES.get(
        status_code, ("エラーが発生しました", "時間をおいてもう一度お試しください。")
    )
    html_body = templates.get_template('error.html').render(
        status_code=status_code,
        title=title,
        message=message or default_msg,
    )
    return HTMLResponse(content=html_body, status_code=status_code, headers=headers)


def _wants_html(request: Request) -> bool:
    accept = request.headers.get('accept', '')
    return 'text/html' in accept or accept in ('', '*/*') and request.method == 'GET' and 'json' not in request.headers.get('content-type', '')


@app.exception_handler(StarletteHTTPException)
async def _http_exception_handler(request: Request, exc: StarletteHTTPException):
    if _wants_html(request):
        return error_page(None, exc.status_code, headers=getattr(exc, 'headers', None))
    title = _ERROR_TITLES.get(exc.status_code, ("エラーが発生しました", ""))[0]
    return JSONResponse({"success": False, "error": title}, status_code=exc.status_code,
                        headers=getattr(exc, 'headers', None))


@app.exception_handler(RequestValidationError)
async def _validation_exception_handler(request: Request, exc: RequestValidationError):
    if _wants_html(request):
        return error_page(None, 400)
    return JSONResponse({"success": False, "error": "リクエストが正しくありません"}, status_code=400)


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception):
    print(f"未処理の例外: {request.method} {request.url.path}: {exc!r}")
    if _wants_html(request):
        return error_page(None, 500)
    return JSONResponse({"success": False, "error": "サーバーエラーが発生しました"}, status_code=500)


async def get_json_silent(request: Request):
    try:
        return await request.json()
    except Exception:
        return {}



@app.middleware("http")
async def response_to_uptimerobot(request: Request, call_next):
    if request.method == 'HEAD':
        return Response(content='', status_code=200)
    return await call_next(request)


# =========================
# 管理画面のサブドメイン分離
# =========================
# 環境変数 ADMIN_HOST(例: admin.talk-ch.com)を設定すると有効になる。未設定なら何も変わらない。
#   ・admin側のURLには /admin が付かない(admin.talk-ch.com/ が管理画面、/db、/shadow_bans …)。内部のルートは今まで通り /admin/…
#   ・admin側で扱うのは管理画面に必要なパスだけ(それ以外は本体サイトへ誘導)
#   ・本体サイト側で GET /admin... を開いたら ADMIN_HOST へ転送する
#   ・セッションCookieはホスト別(ドメイン指定なし)のまま。管理画面は admin 側で別にログインする
#   ・/api/admin/... は本体サイトのスレ画面(削除・非表示ボタン)も使うため、両方のホストで有効のまま
ADMIN_HOST = os.environ.get('ADMIN_HOST', '').strip().lower()
MAIN_ORIGIN = os.environ.get('MAIN_ORIGIN', 'https://talk-ch.com').strip().rstrip('/')
# admin側でそのまま通すパス(/admin を付けない)と、admin側の「/」直下に置く管理ページ(実体は /admin/…)
_ADMIN_HOST_PASSTHRU = {'/login', '/login_secret_8823', '/logout', '/staff_logout', '/favicon.ico', '/robots.txt'}
_ADMIN_HOST_PAGES = {'db', 'shadow_bans', 'reports', 'analytics'}


def _req_host(request: Request) -> str:
    return (request.headers.get('host') or '').split(':')[0].strip().lower()


def _is_admin_host(request: Request) -> bool:
    return bool(ADMIN_HOST) and _req_host(request) == ADMIN_HOST


def _admin_internal_path(path: str):
    """admin側のURL → アプリ内部のルート(/admin付き)。admin側で扱わないパスは None。
    例: / → /admin、/db/xxx → /admin/db/xxx、/login → /login(そのまま)"""
    if path == '/':
        return '/admin'
    if path in _ADMIN_HOST_PASSTHRU or path.startswith('/static/') or path.startswith('/api/admin/'):
        return path
    if path.lstrip('/').split('/', 1)[0] in _ADMIN_HOST_PAGES:
        return '/admin' + path
    return None


def _strip_admin(url: str) -> str:
    """/admin → /、/admin/db → /db、/admin?x=1 → /?x=1(それ以外はそのまま)"""
    m = re.match(r'^/admin(?=$|[/?#])(.*)$', url, re.S)
    if not m:
        return url
    rest = m.group(1)
    return rest if rest.startswith('/') else '/' + rest


_ADMIN_LOCATION_RE = re.compile(r'^((?:https?://[^/]+)?)(/admin(?:[/?#].*)?)$', re.S)
_ADMIN_ATTR_RE = re.compile(r"""(href|action)=(["'])(/admin(?:[/?#][^"']*)?)\2""")


def _admin_attr_sub(m):
    return f'{m.group(1)}={m.group(2)}{_strip_admin(m.group(3))}{m.group(2)}'


_ADMIN_LINK_KEEP_RE = re.compile(r'(href|action)="/(?!admin|api/admin|static/|login|logout|staff_logout|/)')


def _admin_rewrite_main_links(response, request: Request):
    """管理画面(admin側)のHTML内にある本体サイト向けの相対リンクを、本体サイトの絶対URLに直す。
    (/thread/.. /profile/.. /market/.. や「掲示板に戻る」の / など。/admin系は相対のまま)"""
    if not _is_admin_host(request):
        return response
    html = response.body.decode('utf-8')
    html = _ADMIN_LINK_KEEP_RE.sub(lambda m: f'{m.group(1)}="{MAIN_ORIGIN}/', html)
    return HTMLResponse(content=html, status_code=response.status_code)


@app.middleware("http")
async def split_admin_subdomain(request: Request, call_next):
    if not ADMIN_HOST:
        return await call_next(request)
    path = request.url.path
    qs = ('?' + request.url.query) if request.url.query else ''
    if _is_admin_host(request):
        # admin側のURLに /admin は無い(/admin… で来たら、/admin を外したURLへ)
        if path == '/admin' or path.startswith('/admin/'):
            if request.method == 'GET':
                return RedirectResponse(url=_strip_admin(path) + qs, status_code=302)
            return error_page("ページが見つかりません。", 404)
        internal = _admin_internal_path(path)
        if internal is None:
            if request.method == 'GET':
                return RedirectResponse(url=MAIN_ORIGIN + path + qs, status_code=302)
            return error_page("このページは管理画面からは使えません。", 404)
        if internal != path:
            request.scope['path'] = internal
            request.scope['raw_path'] = internal.encode()
        response = await call_next(request)
        # 出力側: リダイレクト先とHTML内のリンクから /admin を外す
        loc = response.headers.get('location')
        if loc:
            m = _ADMIN_LOCATION_RE.match(loc)
            if m:
                response.headers['location'] = m.group(1) + _strip_admin(m.group(2))
        ctype = (response.headers.get('content-type') or '').lower()
        if ctype.startswith('text/html') and not response.headers.get('content-encoding') and hasattr(response, 'body_iterator'):
            chunks = []
            async for c in response.body_iterator:
                chunks.append(c if isinstance(c, bytes) else str(c).encode('utf-8'))
            html = b''.join(chunks).decode('utf-8', 'replace')
            data = _ADMIN_ATTR_RE.sub(_admin_attr_sub, html).encode('utf-8')
            raw = [(k, v) for k, v in response.raw_headers if k.lower() != b'content-length']
            raw.append((b'content-length', str(len(data)).encode()))
            new_resp = Response(content=data, status_code=response.status_code)
            new_resp.raw_headers = raw
            response = new_resp
        response.headers['X-Robots-Tag'] = 'noindex, nofollow'
        if not path.startswith('/static/'):
            response.headers.setdefault('Cache-Control', 'no-store')
        return response
    # 本体サイト側: 管理画面のページ(GET)は admin 側へ転送する
    if request.method == 'GET' and (path == '/admin' or path.startswith('/admin/')):
        return RedirectResponse(url=f'https://{ADMIN_HOST}{_strip_admin(path)}{qs}', status_code=302)
    return await call_next(request)


# =========================
# 簡易アクセス解析
# トップページとスレッド閲覧のPVだけを対象に、非同期(別スレッド)でD1へ記録する。
# レスポンスをブロックしないよう、書き込みはfire-and-forestで投げっぱなしにする。
# =========================

_THREAD_PATH_RE = re.compile(r'^/thread/(\d+)$')


def _classify_user_agent(ua: str):
    ua = (ua or '').lower()
    if 'ipad' in ua or ('tablet' in ua and 'mobile' not in ua):
        device = 'tablet'
    elif 'mobile' in ua or 'iphone' in ua or 'android' in ua:
        device = 'mobile'
    else:
        device = 'pc'

    if 'edg/' in ua:
        browser = 'Edge'
    elif 'opr/' in ua or 'opera' in ua:
        browser = 'Opera'
    elif 'chrome/' in ua:
        browser = 'Chrome'
    elif 'firefox/' in ua:
        browser = 'Firefox'
    elif 'safari/' in ua:
        browser = 'Safari'
    else:
        browser = 'Other'
    return device, browser


def _log_page_view_enqueue(path, thread_id, visitor_token, referrer_host, device, browser):
    """アクセス解析の1件を書き込みキューに積む(ノンブロッキング)。

    旧実装はリクエストごとに asyncio.to_thread で新規スレッドを生成しており、
    GET / の連打だけでスレッド枠が枯渇し、本来のユーザー応答が待たされていた。
    キューが満杯のときは記録を捨てる(応答速度を最優先する)。
    """
    try:
        _pv_queue.put_nowait(
            (path, thread_id, visitor_token, referrer_host, device, browser)
        )
    except asyncio.QueueFull:
        pass


async def _pv_writer():
    """キューに積まれたアクセス解析を、専用の1タスクから順にDBへ書く。
    スレッドを新規生成しないので、アクセス急増時もユーザー応答を圧迫しない。"""
    sql = ("INSERT INTO page_views (path, thread_id, visitor_token, "
           "referrer_host, device, browser) VALUES (?, ?, ?, ?, ?, ?)")
    while True:
        batch = [await _pv_queue.get()]
        try:
            await asyncio.sleep(2)  # 少し溜めて1トランザクションでまとめて書く
            while len(batch) < 200:
                try:
                    batch.append(_pv_queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            conn = await _get_db_conn()
            async with _db_lock:
                try:
                    await conn.executemany(sql, [list(a) for a in batch])
                    await conn.commit()
                except Exception as e:
                    try:
                        await conn.rollback()
                    except Exception:
                        pass
                    print(f"アクセス解析ログエラー: {e}")
        finally:
            for _ in batch:
                _pv_queue.task_done()


@app.middleware("http")
async def track_page_views(request: Request, call_next):
    response = await call_next(request)

    try:
        if request.method != 'GET':
            return response

        path = request.url.path
        thread_id = None
        if path != '/':
            m = _THREAD_PATH_RE.match(path)
            if not m:
                return response  # トップページとスレッド閲覧以外は記録しない
            thread_id = int(m.group(1))

        # 「ユニーク」の目安として既存のuser_bbs_tokenを使う。無ければ初回訪問なので
        # IP+UAから一時的なキーを作る(cookieの発行自体はルート側の責務のまま触らない)。
        visitor_token = request.cookies.get('user_bbs_token')
        if not visitor_token:
            client_ip = get_client_ip(request)
            ua_for_hash = request.headers.get('user-agent', '')
            visitor_token = 'tmp:' + hashlib.sha256(f"{client_ip}:{ua_for_hash}".encode()).hexdigest()[:16]

        referrer_host = ''
        referrer = request.headers.get('referer', '')
        if referrer:
            try:
                host = urlparse(referrer).netloc
                if host and host != request.url.netloc:
                    referrer_host = host
            except Exception:
                referrer_host = ''

        device, browser = _classify_user_agent(request.headers.get('user-agent', ''))

        # 有界キューに積むだけ(ノンブロッキング)。実際の書き込みは _pv_writer が行う。
        _log_page_view_enqueue(
            path, thread_id, visitor_token, referrer_host, device, browser
        )
    except Exception as e:
        print(f"アクセス解析トラッキングエラー: {e}")

    return response


@app.middleware("http")
async def enforce_ban_and_issue_ids(request: Request, call_next):
    """全リクエストの入口でBAN判定し、全訪問者に2本の識別cookieを発行する。
    (旧実装は各ルートが個別に判定・発行していたため、判定漏れや cookie 未発行のルートがあった)"""
    path = request.url.path
    if path.startswith('/static/') or request.method in ('OPTIONS', 'HEAD'):
        return await call_next(request)

    cookies = dict(request.cookies)
    issue = {}
    for name in ('user_bbs_token', BAN_DEV_COOKIE):
        if not _valid_token(cookies.get(name)):
            issue[name] = str(uuid.uuid4())
            cookies[name] = issue[name]
    if issue:
        # 同じリクエストの後続ルートにも新しい識別子が見えるよう、cookieヘッダを書き換える
        headers = [(k, v) for k, v in request.scope['headers'] if k != b'cookie']
        headers.append((b'cookie', "; ".join(f"{k}={v}" for k, v in cookies.items()).encode('latin-1', 'ignore')))
        request.scope['headers'] = headers

    hit = await check_visitor_ban(request)
    if hit:
        wants_json = path.startswith('/api/') or request.method != 'GET' or not _wants_html(request)
        if wants_json:
            resp = JSONResponse({"success": False, "error": _BAN_MESSAGE}, status_code=403)
        else:
            resp = error_page(_BAN_MESSAGE, 403)
        # 消されていたcookieはBAN済みの識別子として植え直す(ここでBANされるのは確定した相手のみ)
        _set_id_cookies(resp, request, {k: v for k, v in cookies.items() if k in ('user_bbs_token', BAN_DEV_COOKIE)})
        return resp

    response = await call_next(request)
    to_set = {k: v for k, v in issue.items() if not _response_sets_cookie(response, k)}
    if to_set:
        _set_id_cookies(response, request, to_set)
    return response



THREAD_CATEGORIES = [
    ('announcement', 'お知らせ', 'red'),
    ('chat',         '雑談',      'blue'),
    ('tech',         '技術・学問', 'purple'),
    ('ops',          '運営・要望', 'slate'),
    ('anime',        'アニメ・漫画', 'pink'),
    ('gadget',       'ガジェット', 'teal'),
    ('ai_it',        'AI・IT',    'indigo'),
    ('game',         'ゲーム',    'amber'),
    ('other',        'その他',    'gray'),
]
THREAD_CATEGORY_VALUES = {c[0] for c in THREAD_CATEGORIES}
THREAD_CATEGORY_LABELS = {c[0]: c[1] for c in THREAD_CATEGORIES}

# プロフィールに表示する役職バッジ(users.role の値 → 表示名とCSSクラス)。
# 一般ユーザー('user' / 空)は表示しない。
ROLE_BADGES = {
    'admin':     {'label': '管理人★',           'cls': 'role-admin'},
    'pr':        {'label': '公式広報',           'cls': 'role-pr'},
    'proposal':  {'label': '提案収集長',         'cls': 'role-proposal'},
    'log':       {'label': 'まとめ・ログ編纂係', 'cls': 'role-log'},
    'patrol':    {'label': '巡回警備',           'cls': 'role-patrol'},
    'dev':       {'label': '治安維持部',             'cls': 'role-dev'},
}
THREAD_CATEGORY_COLORS = {c[0]: c[2] for c in THREAD_CATEGORIES}
DEFAULT_THREAD_CATEGORY = 'other'


THREAD_SORT_OPTIONS = [
    ('latest_activity', '最終更新順',              'last_activity DESC'),
    ('id_desc',          'スレ番号（最新順）',       't.id DESC'),
    ('id_asc',            'スレ番号（#1から順）',    't.id ASC'),
    ('replies_desc',      'レス数が多い順',          'replies_count DESC'),
    ('viewers_desc',      '閲覧人数順',              'thread_active_count DESC'),
]
THREAD_SORT_SQL = {s[0]: s[2] for s in THREAD_SORT_OPTIONS}
DEFAULT_THREAD_SORT = 'latest_activity'


SQLITE_DB_PATH = os.environ.get('SQLITE_DB_PATH', '/var/www/app_database.db')

# 書き込み系(INSERT/UPDATE/DELETE/REPLACE)かどうかを判定する。
# 書き込みクエリは実行後に自動で commit() する。
_DB_WRITE_RE = re.compile(r"\s*(INSERT|UPDATE|DELETE|REPLACE)\b", re.IGNORECASE)

_db_conn: aiosqlite.Connection | None = None
# aiosqlite の1コネクションは内部的に単一スレッドで直列実行されるが、
# 「execute→(必要なら)fetch→commit」を1トランザクションとして扱うため、
# 呼び出し全体をこのロックで直列化し、他コルーチンの書き込みが
# commit前に割り込まない(=読み取りが未コミットの中間状態を見ない)ようにする。
_db_lock = asyncio.Lock()


async def _get_db_conn() -> aiosqlite.Connection:
    """起動フック完了前に呼ばれた場合の保険として、ここでも遅延初期化する
    (通常は _startup_db で初期化済みのものがそのまま返る)。"""
    global _db_conn
    if _db_conn is None:
        _db_conn = await aiosqlite.connect(SQLITE_DB_PATH)
        _db_conn.row_factory = aiosqlite.Row
        await _db_conn.execute("PRAGMA journal_mode=WAL")
        await _db_conn.execute("PRAGMA foreign_keys=ON")
        await _db_conn.execute("PRAGMA synchronous=NORMAL")   # WALなら安全。コミットごとのfsyncが大幅に減る
        await _db_conn.execute("PRAGMA busy_timeout=5000")
        await _db_conn.execute("PRAGMA journal_size_limit=67108864")  # WALファイルの肥大防止(64MB)
        # 8GB RAM / SSD向け。SQLiteの読み取りキャッシュを確保し、ソート用一時領域をRAMに置く。
        await _db_conn.execute("PRAGMA cache_size=-65536")             # 64MiBのページキャッシュ
        await _db_conn.execute("PRAGMA mmap_size=268435456")            # 読み取りmmap上限256MiB
        await _db_conn.execute("PRAGMA temp_store=MEMORY")              # 一時テーブル・ソート用
        await _db_conn.commit()
    return _db_conn


# ポイント処理(points_service)は広告機能から独立した汎用モジュール。
# 起動時に一度だけ、このアプリのDB接続取得関数と排他ロックを登録しておく。
# _get_db_conn の定義より後に置くこと(この行はモジュール読み込み時に
# 即座に実行される通常の関数呼び出しなので、_get_db_conn という名前が
# 既に定義済みである必要がある)。
points_service.init(_get_db_conn, _db_lock)

# === カジノ追加 ===
casino_service.init(_get_db_conn, _db_lock)
casino_games.register_all(casino_service)
# ==================

# === 管理画面: DB閲覧・編集(admin専用 / admin_db.py) ===
import admin_db


async def _admin_db_verify_pw(request: Request, password: str) -> bool:
    """DB画面で書き換える前に、ログイン中の admin 本人のパスワードを確認する。
    (セッションの role だけでなく、DB上でも今 admin であることを確認する)"""
    uid = request.session.get('staff_id')
    if not uid or not password:
        return False
    res = await execute_query("SELECT password_hash FROM users WHERE id = ? AND role = 'admin'", [uid])
    return bool(res) and bool(await pw_check(res[0]['password_hash'], password))


admin_db.init(_get_db_conn, _db_lock, lambda r: get_client_ip(r), _admin_db_verify_pw)
app.include_router(admin_db.router)
# ======================================================


# ---------------------------------------------------------------------
# 読み取り専用コネクションのプール
# ---------------------------------------------------------------------
# 旧実装は「SELECTも書き込みも1本の接続+1本のロック」で直列に流していたため、
# ロビー1回で十数本のSELECTが1列に並び、i3-9100の4コアのうち実質1コアしか
# DB処理に使えていなかった。WALモードなら読み取りは書き込みと同時に走らせられる
# ので、SELECTだけを専用の接続(複数)に回す。書き込みと points_service などの
# 「ロックを握ったまま複数文を流す処理」は従来どおり1本の書き込み用接続に残す
# (ここは一切変えない)。読み取り接続は「コミット済みのデータ」しか見ないので、
# 二重消費・二重購入の防止にも影響しない。
SQLITE_READERS = max(0, int(os.environ.get('SQLITE_READERS', '3')))   # 0 なら従来動作
_read_pool: "asyncio.Queue | None" = None
_read_conns: list = []
_SELECT_RE = re.compile(r"\s*SELECT\b", re.IGNORECASE)


async def _init_read_pool():
    global _read_pool
    if _read_pool is not None or SQLITE_READERS <= 0:
        return
    pool = asyncio.Queue()
    conns = []
    try:
        for _ in range(SQLITE_READERS):
            c = await aiosqlite.connect(SQLITE_DB_PATH)
            c.row_factory = aiosqlite.Row
            await c.execute("PRAGMA busy_timeout=5000")
            await c.execute("PRAGMA query_only=ON")            # 読み取り専用(誤って書き込まない保険)
            await c.execute("PRAGMA cache_size=-16384")        # 1接続あたり16MiB
            await c.execute("PRAGMA mmap_size=268435456")      # mmapはOSのページキャッシュを共有するので実メモリは増えない
            await c.execute("PRAGMA temp_store=MEMORY")
            conns.append(c)
            pool.put_nowait(c)
    except Exception as e:
        print(f"読み取り用接続の作成に失敗(従来の1接続動作で続行します): {e}")
        for c in conns:
            try:
                await c.close()
            except Exception:
                pass
        return
    _read_conns.extend(conns)
    _read_pool = pool
    print(f"[db] 読み取り専用接続を{len(conns)}本用意しました")


async def _close_read_pool():
    global _read_pool
    _read_pool = None
    while _read_conns:
        c = _read_conns.pop()
        try:
            await c.close()
        except Exception:
            pass


async def _execute_read(sql, params):
    """SELECTを読み取り専用接続で実行する。失敗したら呼び出し側が従来経路に切り替える。"""
    global _d1_slow_query_total
    pool = _read_pool
    conn = await pool.get()
    try:
        started = time.perf_counter()
        # execute_fetchall は実行〜取得〜cursorクローズを1回のスレッド往復で済ませる
        rows = await conn.execute_fetchall(sql, params or [])
        result = [dict(r) for r in rows]
        elapsed_ms = (time.perf_counter() - started) * 1000
        if elapsed_ms >= D1_SLOW_QUERY_MS:
            _d1_slow_query_total += 1
            print(f"SQLite 低速クエリ(読取): {elapsed_ms:.0f}ms / {' '.join(sql.split())[:160]}")
        return result
    finally:
        pool.put_nowait(conn)


async def execute_query(sql, params=None):
    """ローカル SQLite(aiosqlite)へ非同期で問い合わせる。

    旧実装(query_d1)と同じ呼び出し形式・戻り値形式を維持する:
    - SELECT: 辞書(dict)のリストを返す(カラム名でアクセス可能)。
    - INSERT/UPDATE/DELETE: 実行後に自動で commit() し、空リストを返す。
    """
    global _d1_slow_query_total
    if _read_pool is not None and sql and _SELECT_RE.match(sql):
        try:
            return await _execute_read(sql, params)
        except Exception as e:
            print(f"SQLite Query Error(読取): {e} / {sql[:200]}")
            return []
    conn = await _get_db_conn()
    is_write = bool(_DB_WRITE_RE.match(sql or ""))

    async with _db_lock:
        started = time.perf_counter()
        try:
            cursor = await conn.execute(sql, params or [])
            try:
                if is_write:
                    await conn.commit()
                    result = []
                else:
                    rows = await cursor.fetchall()
                    result = [dict(row) for row in rows]
            finally:
                await cursor.close()

            elapsed_ms = (time.perf_counter() - started) * 1000
            if elapsed_ms >= D1_SLOW_QUERY_MS:
                _d1_slow_query_total += 1
                print(f"SQLite 低速クエリ: {elapsed_ms:.0f}ms / {' '.join(sql.split())[:160]}")   # 改行入りSQLも1行で出す

            return result
        except Exception as e:
            try:
                await conn.rollback()
            except Exception:
                pass
            print(f"SQLite Query Error: {e} / {sql[:200] if sql else sql}")
            return []



_last_cpu_usage_usec = None
_last_cpu_check_time = None


def read_cgroup_memory():
    try:
        with open('/sys/fs/cgroup/memory.current') as f:
            used = int(f.read().strip())
        with open('/sys/fs/cgroup/memory.max') as f:
            limit_raw = f.read().strip()
            limit = None if limit_raw == 'max' else int(limit_raw)
        return used, limit
    except Exception:
        pass
    try:
        with open('/sys/fs/cgroup/memory/memory.usage_in_bytes') as f:
            used = int(f.read().strip())
        with open('/sys/fs/cgroup/memory/memory.limit_in_bytes') as f:
            limit = int(f.read().strip())
            if limit > 10**15:
                limit = None
        return used, limit
    except Exception:
        return None, None


def read_cgroup_cpu_percent():
    global _last_cpu_usage_usec, _last_cpu_check_time
    try:
        usage_usec = None
        with open('/sys/fs/cgroup/cpu.stat') as f:
            for line in f:
                k, v = line.strip().split()
                if k == 'usage_usec':
                    usage_usec = int(v)
                    break
        if usage_usec is None:
            return None

        quota_cores = None
        try:
            with open('/sys/fs/cgroup/cpu.max') as f:
                parts = f.read().strip().split()
                if parts[0] != 'max':
                    quota_cores = int(parts[0]) / int(parts[1])
        except Exception:
            pass

        now = time.time()
        percent = None
        if _last_cpu_usage_usec is not None and _last_cpu_check_time is not None:
            usec_delta = usage_usec - _last_cpu_usage_usec
            time_delta = now - _last_cpu_check_time
            if time_delta > 0 and usec_delta >= 0:
                cores_used = (usec_delta / 1_000_000) / time_delta
                denom = quota_cores or (os.cpu_count() or 1)
                percent = round((cores_used / denom) * 100, 1)

        _last_cpu_usage_usec = usage_usec
        _last_cpu_check_time = now
        return percent
    except Exception:
        return None


_last_net_rx_bytes = None
_last_net_tx_bytes = None
_last_net_check_time = None


def read_network_speed():
    global _last_net_rx_bytes, _last_net_tx_bytes, _last_net_check_time
    try:
        rx_total = 0
        tx_total = 0
        with open('/proc/net/dev') as f:
            lines = f.readlines()[2:]
        for line in lines:
            if ':' not in line:
                continue
            iface, rest = line.split(':', 1)
            iface = iface.strip()
            if iface == 'lo':
                continue
            fields = rest.split()
            rx_total += int(fields[0])
            tx_total += int(fields[8])

        now = time.time()
        rx_speed = tx_speed = None
        if _last_net_rx_bytes is not None and _last_net_check_time is not None:
            time_delta = now - _last_net_check_time
            if time_delta > 0:
                rx_speed = max(0, (rx_total - _last_net_rx_bytes) / time_delta)
                tx_speed = max(0, (tx_total - _last_net_tx_bytes) / time_delta)

        _last_net_rx_bytes = rx_total
        _last_net_tx_bytes = tx_total
        _last_net_check_time = now
        return rx_speed, tx_speed
    except Exception:
        return None, None


CF_SHARED_SECRET = os.environ.get('CF_SHARED_SECRET')

# 画像・アーカイブの置き場所(SATA SSD上のローカルS3互換・MinIO/Garage等、またはCloudflare R2)。
# ローカルS3互換を叩く場合、http://host:9000/bucket 形式(pathスタイル)でのアクセスと
# 接続プール数の拡張が必要になるため、botocoreのConfigで明示する。
from botocore.config import Config as _BotoConfig

_S3_ADDRESSING = os.environ.get('S3_ADDRESSING_STYLE', 'path')
s3_client = boto3.client(
    's3',
    endpoint_url=os.environ.get('R2_ENDPOINT'),
    aws_access_key_id=os.environ.get('R2_ACCESS_KEY_ID'),
    aws_secret_access_key=os.environ.get('R2_SECRET_ACCESS_KEY'),
    region_name=os.environ.get('R2_REGION', 'auto'),
    config=_BotoConfig(
        max_pool_connections=int(os.environ.get('S3_POOL_MAX', '30')),
        connect_timeout=float(os.environ.get('S3_CONNECT_TIMEOUT', '3.0')),
        read_timeout=float(os.environ.get('S3_READ_TIMEOUT', '20.0')),
        retries={'max_attempts': 2, 'mode': 'standard'},
        s3={'addressing_style': _S3_ADDRESSING},
    ),
)
R2_BUCKET_NAME = os.environ.get('R2_BUCKET_NAME', 'bbs-images')
R2_PUBLIC_URL = os.environ.get('R2_PUBLIC_URL')


# =========================
# Garage 公開オブジェクト配信
# =========================

_PUBLIC_OBJECT_KEY_PATTERNS = (
    re.compile(r'avatars/[A-Za-z0-9_-]+_[0-9a-f]{32}\.webp'),
    re.compile(r'group_icons/[0-9]+_[0-9a-f]{32}\.webp'),
    re.compile(r'market/[0-9a-f]{32}\.webp'),
    re.compile(r'market/fonts/[0-9a-f]{32}\.(?:woff2|woff|ttf|otf)'),
    re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.(?:webp|gif|png)'),
    re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.(?:webp|gif|png|jpe?g)'),
    re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'),
)


def _is_public_object_key(key: str) -> bool:
    """公開を許可したオブジェクトキーだけを通す。"""
    if not key or '..' in key or '\\' in key or key.startswith('/'):
        return False
    return any(pattern.fullmatch(key) for pattern in _PUBLIC_OBJECT_KEY_PATTERNS)


@app.get('/cdn/{key:path}')
async def cdn_public_object(key: str):
    """公開対象のオブジェクトだけGarageから取得して配信する。"""
    if not _is_public_object_key(key):
        return PlainTextResponse('Not Found', status_code=404)

    try:
        obj = await run_in_threadpool(
            lambda: s3_client.get_object(Bucket=R2_BUCKET_NAME, Key=key)
        )
        data = await run_in_threadpool(obj['Body'].read)

        content_type = obj.get('ContentType') or 'application/octet-stream'
        cache_control = obj.get('CacheControl') or 'public, max-age=3600'

        return Response(
            content=data,
            media_type=content_type,
            headers={
                'Cache-Control': cache_control,
                'X-Content-Type-Options': 'nosniff',
            },
        )
    except Exception as e:
        print(f"CDNオブジェクト取得エラー(key={key}): {e}")
        return PlainTextResponse('Not Found', status_code=404)


ALLOWED_AVATAR_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.webp', '.gif'}
ALLOWED_AVATAR_CONTENT_TYPES = {'image/png', 'image/jpeg', 'image/webp', 'image/gif'}
MAX_AVATAR_SIZE_BYTES = 3 * 1024 * 1024  # 3MB（アップロード時点の元ファイルに対する上限）

AVATAR_TARGET_SIZE = 256   # 変換後の一辺のピクセル数（正方形）
AVATAR_WEBP_QUALITY = 82   # WebPの圧縮品質(1-100)


def process_avatar_image(raw_bytes: bytes) -> bytes:
    """アップロードされた画像を
      1) EXIFの向き情報を反映して正立させる（EXIF自体は破棄しプライバシー保護）
      2) 中央を正方形にクロップ
      3) AVATAR_TARGET_SIZEにリサイズ（アップスケールはしない）
      4) 軽量なWebPに変換
    してbytesで返す。破損ファイルや非対応形式の場合はValueErrorを送出する。
    """
    try:
        img = security_guard.open_image_safely(raw_bytes, draft_to=(512, 512))  # 解凍爆弾などをデコード前に弾く
        img.load()  # ここで実際にデコードし、壊れた/偽装ファイルを検知する
    except Exception:
        raise ValueError("invalid_image")

    # GIFなどの複数フレーム画像は先頭フレームのみを使用する
    if getattr(img, "is_animated", False):
        img.seek(0)

    img = ImageOps.exif_transpose(img)

    has_alpha = img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info)
    img = img.convert('RGBA') if has_alpha else img.convert('RGB')

    w, h = img.size
    side = min(w, h)
    left = (w - side) // 2
    top = (h - side) // 2
    img = img.crop((left, top, left + side, top + side))

    target = min(AVATAR_TARGET_SIZE, side)
    img = img.resize((target, target), Image.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format='WEBP', quality=AVATAR_WEBP_QUALITY, method=4)
    return buf.getvalue()


REPLY_IMAGE_MAX_DIMENSION = 1600  # 投稿画像の長辺の最大ピクセル数(アップスケールはしない)
REPLY_IMAGE_WEBP_QUALITY = 85


_ANIM_EXT = {'GIF': '.gif', 'WEBP': '.webp', 'PNG': '.png'}
_EXT_MIME = {'.gif': 'image/gif', '.webp': 'image/webp', '.png': 'image/png'}


def process_reply_image(raw_bytes: bytes, orig_ext: str) -> tuple[bytes, str]:
    """投稿画像をアップロード前に軽量化する。
    スマホ撮影の写真(数MB・数千px四方)がそのままR2に置かれると、
    そのスレを開いた閲覧者全員がフルサイズをダウンロードすることになり
    表示速度に直結するため、長辺を上限内に縮小しWebPへ変換して容量を落とす。
    アニメーションGIFはWebP変換で動きが失われるため、サイズ上限チェックのみでそのまま返す。
    破損ファイルや非対応形式の場合はValueErrorを送出する(呼び出し側でアップロード自体をスキップする)。
    """
    try:
        img = security_guard.open_image_safely(raw_bytes, draft_to=(REPLY_IMAGE_MAX_DIMENSION, REPLY_IMAGE_MAX_DIMENSION))
        img.load()
    except Exception:
        raise ValueError("invalid_image")

    if getattr(img, "is_animated", False):
        if len(raw_bytes) > security_guard.MAX_ANIMATION_BYTES:
            raise ValueError("animation_too_large")
        # 拡張子・Content-Typeはクライアント申告ではなく、Pillowが判定した実際の形式から決める(HTMLポリグロット対策)
        return raw_bytes, _ANIM_EXT.get(img.format, '.gif')

    img = ImageOps.exif_transpose(img)

    has_alpha = img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info)
    img = img.convert('RGBA') if has_alpha else img.convert('RGB')

    w, h = img.size
    longest = max(w, h)
    if longest > REPLY_IMAGE_MAX_DIMENSION:
        scale = REPLY_IMAGE_MAX_DIMENSION / longest
        img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format='WEBP', quality=REPLY_IMAGE_WEBP_QUALITY, method=4)
    return buf.getvalue(), '.webp'


DM_GIF_MAX_FRAMES = 50                     # DM画像(GIF)のフレーム数の上限
DM_GIF_MAX_TOTAL_PIXELS = 100_000_000      # DM画像(GIF)の「縦×横×フレーム数」の上限
DM_STORED_WEBP_MAX_BYTES = 2 * 1024 * 1024  # R2に保存するWebPのサイズ上限
# WebP化で上限を超えたときに順に試す(長辺, 品質)。同じ長辺のときはリサイズをやり直さない
DM_WEBP_ATTEMPTS = (
    (REPLY_IMAGE_MAX_DIMENSION, REPLY_IMAGE_WEBP_QUALITY),
    (REPLY_IMAGE_MAX_DIMENSION, 70),
    (1280, 60),
    (1024, 50),
)


def _dm_sniff_image_kind(raw: bytes):
    """先頭バイトから実際の形式を判定する(拡張子・Content-Typeは信用しない)。対応外は None。"""
    if raw[:3] == b'\xff\xd8\xff':
        return 'jpeg'
    if raw[:8] == b'\x89PNG\r\n\x1a\n':
        return 'png'
    if raw[:6] in (b'GIF87a', b'GIF89a'):
        return 'gif'
    if raw[:4] == b'RIFF' and raw[8:12] == b'WEBP':
        return 'webp'
    return None


def _scan_gif_frames(raw: bytes) -> int:
    """GIFのブロック構造だけをたどってフレーム数を数える(画素のデコードはしない)。
    Pillowのn_frames / is_animatedは、数えたあとに先頭フレームへ巻き戻すため
    先に load() 済みの先頭フレームを捨てて再デコードになる。ここでは Pillow を使わずバイト列だけを読み、
    上限を超えた時点で打ち切る。上限超過は ValueError('gif_too_many_frames' / 'gif_too_many_pixels')、
    構造が壊れていれば ValueError('invalid_image')。"""
    n = len(raw)
    if n < 13:
        raise ValueError("invalid_image")
    canvas_w, canvas_h = struct.unpack_from('<HH', raw, 6)
    canvas_area = canvas_w * canvas_h
    packed = raw[10]
    pos = 13
    if packed & 0x80:
        pos += 3 * (1 << ((packed & 7) + 1))      # グローバルカラーテーブル

    def skip_sub_blocks(p: int) -> int:
        while True:
            if p >= n:
                raise ValueError("invalid_image")
            size = raw[p]
            p += 1 + size
            if size == 0:
                return p
            if p > n:
                raise ValueError("invalid_image")

    frames = 0
    total_pixels = 0
    while pos < n:
        block = raw[pos]
        if block == 0x3B:                          # 終端
            break
        if block == 0x21:                          # 拡張ブロック(ラベル1バイト + サブブロック列)
            pos = skip_sub_blocks(pos + 2)
        elif block == 0x2C:                        # 画像ブロック
            if pos + 10 > n:
                raise ValueError("invalid_image")
            frame_w, frame_h = struct.unpack_from('<HH', raw, pos + 5)
            local_packed = raw[pos + 9]
            pos += 10
            if local_packed & 0x80:
                pos += 3 * (1 << ((local_packed & 7) + 1))   # ローカルカラーテーブル
            pos = skip_sub_blocks(pos + 1)         # LZW最小コードサイズ(1バイト) + 画素データ
            frames += 1
            if frames > DM_GIF_MAX_FRAMES:
                raise ValueError("gif_too_many_frames")
            total_pixels += max(canvas_area, frame_w * frame_h)
            if total_pixels > DM_GIF_MAX_TOTAL_PIXELS:
                raise ValueError("gif_too_many_pixels")
        else:
            raise ValueError("invalid_image")
    if frames == 0:
        raise ValueError("invalid_image")
    return frames


def process_dm_image(raw_bytes: bytes) -> tuple[bytes, str]:
    """DM・グループの添付画像をR2に置く前に検査・軽量化する。(bytes, 拡張子) を返す。
    ・形式は先頭バイトで判定する
    ・GIFは先にブロック構造だけを調べ(デコードなし)、フレーム数・総ピクセル数の上限を超えるものは
      Pillowで開く前に弾く
    ・複数フレームのGIFだけはそのまま保存する(動きが失われるため)。それ以外はWebPの静止画に変換する
      (アニメWebP・APNGも先頭フレームのみ)
    ・WebPが上限を超えるときは、すでにデコード済みの画素から長辺・品質を下げて作り直す(再デコードはしない)
    ・どの経路でも画素のデコードは先頭フレームの1回だけ
    不正・非対応・上限超過は ValueError(理由コード)で知らせる。"""
    kind = _dm_sniff_image_kind(raw_bytes)
    if kind is None:
        raise ValueError("invalid_image")

    animated_gif = False
    if kind == 'gif':
        animated_gif = _scan_gif_frames(raw_bytes) > 1
        if animated_gif and len(raw_bytes) > security_guard.MAX_ANIMATION_BYTES:
            raise ValueError("animation_too_large")

    try:
        img = security_guard.open_image_safely(raw_bytes, draft_to=(REPLY_IMAGE_MAX_DIMENSION, REPLY_IMAGE_MAX_DIMENSION))
        img.load()
    except Exception:
        raise ValueError("invalid_image")

    if animated_gif:
        return raw_bytes, '.gif'

    img = ImageOps.exif_transpose(img)
    has_alpha = img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info)
    img = img.convert('RGBA') if has_alpha else img.convert('RGB')

    w, h = img.size
    longest = max(w, h)
    last_target = None
    work = img
    for max_dim, quality in DM_WEBP_ATTEMPTS:
        target = min(longest, max_dim)             # 拡大はしない
        if target != last_target:
            if target == longest:
                work = img
            else:
                scale = target / longest
                work = img.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)
            last_target = target
        buf = io.BytesIO()
        work.save(buf, format='WEBP', quality=quality, method=4)
        if buf.tell() <= DM_STORED_WEBP_MAX_BYTES:
            return buf.getvalue(), '.webp'
    raise ValueError("webp_too_large")


RESEND_API_KEY = os.environ.get('RESEND_API_KEY')
RESEND_FROM_EMAIL = os.environ.get('RESEND_FROM_EMAIL', 'noreply@example.com')
SITE_BASE_URL = os.environ.get('SITE_BASE_URL', 'http://localhost:8080')


async def send_email(to_email: str, subject: str, html_body: str) -> bool:
    
    if not RESEND_API_KEY:
        print(f"[メール送信スキップ] RESEND_API_KEY未設定 -> {to_email}: {subject}")
        return False
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {RESEND_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "from": RESEND_FROM_EMAIL,
                    "to": [to_email],
                    "subject": subject,
                    "html": html_body,
                },
            )
            if resp.status_code >= 400:
                print(f"Resend送信エラー: {resp.status_code} {resp.text}")
                return False
            return True
    except Exception as e:
        print(f"メール送信例外: {e}")
        return False


LAST_THREAD_TIMES = {}
LAST_REPLY_TIMES = {}
LAST_REPLY_SIGNATURES = {}

# 「BANされていない」と判定したIPだけを短期キャッシュする。
# BAN(True)側は即時反映させたいのでキャッシュしない。
_BANNED_IP_CACHE = {}
_BANNED_IP_CACHE_TTL = 30
_BANNED_TOKEN_CACHE = {}


def get_daily_user_id(ip_address):
    today_str = datetime.now().strftime('%Y-%m-%d')
    raw_str = f"{ip_address}_{today_str}"
    hashed = hashlib.md5(raw_str.encode('utf-8')).hexdigest()
    return hashed[:8]


def resolve_op_user_id(thread_row: dict):
    """スレの表示ID(ID:xxxxx)を決定する。
    ログイン会員が立てたスレはthreads.user_idに固定IDが保存されているのでそれを使う。
    それが無い(ログイン機能導入前の古いスレ)場合のみ、従来通りIPから日替わりIDを計算する。"""
    if not thread_row:
        return None
    stored = thread_row.get('user_id')
    if stored:
        return stored
    ip = thread_row.get('ip_address')
    return get_daily_user_id(ip) if ip else None


# =========================
# クライアントIPの判定(プロキシヘッダーの詐称対策)
# =========================
# CF-Connecting-IP / X-Forwarded-For はクライアントが自由に付けられるヘッダーなので、
# 直の接続元(ピア)が信頼できるプロキシのときだけ採用する。
# 直接オリジンへ繋いでヘッダーを詐称されると、IP単位のレート制限・BAN・AdGemのIP許可判定を
# すべてすり抜けられてしまうため。
#   TRUSTED_PROXY_CIDRS : 信頼するプロキシのCIDR(カンマ区切り)。既定はループバックのみ。
#   TRUST_CLOUDFLARE     : Cloudflareの公開IP帯も信頼するか(既定=1)。TCPの送信元アドレスは詐称できないため、
#                          CloudflareのIP帯を信頼しても安全。オリジンがCloudflare経由でしか届かない構成では必須。
#                          0 にすると「ループバック + TRUSTED_PROXY_CIDRS」だけを信頼する。
_CLOUDFLARE_NETS = (
    '173.245.48.0/20', '103.21.244.0/22', '103.22.200.0/22', '103.31.4.0/22', '141.101.64.0/18',
    '108.162.192.0/18', '190.93.240.0/20', '188.114.96.0/20', '197.234.240.0/22', '198.41.128.0/17',
    '162.158.0.0/15', '104.16.0.0/13', '104.24.0.0/14', '172.64.0.0/13', '131.0.72.0/22',
    '2400:cb00::/32', '2606:4700::/32', '2803:f800::/32', '2405:b500::/32', '2405:8100::/32',
    '2a06:98c0::/29', '2c0f:f248::/32',
)


def _build_trusted_proxy_nets():
    nets = [ipaddress.ip_network('127.0.0.0/8'), ipaddress.ip_network('::1/128')]
    for item in os.environ.get('TRUSTED_PROXY_CIDRS', '').split(','):
        item = item.strip()
        if not item:
            continue
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            print(f"TRUSTED_PROXY_CIDRS の書式が不正です(無視します): {item}")
    if os.environ.get('TRUST_CLOUDFLARE', '1') != '0':
        for item in _CLOUDFLARE_NETS:
            nets.append(ipaddress.ip_network(item))
    return tuple(nets)


TRUSTED_PROXY_NETS = _build_trusted_proxy_nets()


def normalize_ip(value):
    """IP文字列を正規化する(ポート・角括弧・引用符を落とし、不正ならNone)。"""
    if not value:
        return None
    v = str(value).strip().strip('"').strip()
    if v.startswith('['):                       # [2001:db8::1]:443
        v = v[1:].split(']', 1)[0]
    elif v.count(':') == 1:                     # 203.0.113.5:5678
        host, _, port = v.rpartition(':')
        if port.isdigit():
            v = host
    try:
        return str(ipaddress.ip_address(v))
    except ValueError:
        return None


def _peer_is_trusted_proxy(peer):
    try:
        addr = ipaddress.ip_address(peer)
    except (ValueError, TypeError):
        return False
    return any(addr in net for net in TRUSTED_PROXY_NETS)


def _resolve_client_ip(peer, cf_header=None, xff=None, real=None):
    """ピアが信頼できるプロキシのときだけ、転送ヘッダーから元のクライアントIPを採用する。"""
    if _peer_is_trusted_proxy(peer):
        raw = cf_header or real or xff
        if raw:
            candidate = str(raw).split(',')[0]      # X-Forwarded-For は左端が元のクライアント
            ip = normalize_ip(candidate)
            if ip:
                return ip
    return normalize_ip(peer) or peer


def get_client_ip(request: Request):
    peer = request.client.host if request.client else None
    return _resolve_client_ip(
        peer,
        cf_header=request.headers.get('CF-Connecting-IP'),
        xff=request.headers.get('X-Forwarded-For'),
        real=request.headers.get('X-Real-IP'),
    )


def _ip_from_scope(scope):
    """ASGI scope(生のheaders)からクライアントIPを決める。ミドルウェア用。"""
    headers = {k: v for k, v in scope.get('headers', [])}
    client = scope.get('client')
    peer = client[0] if client else None
    return _resolve_client_ip(
        peer,
        cf_header=(headers.get(b'cf-connecting-ip') or b'').decode('latin-1'),
        xff=(headers.get(b'x-forwarded-for') or b'').decode('latin-1'),
        real=(headers.get(b'x-real-ip') or b'').decode('latin-1'),
    )


def _ip_from_ws(websocket):
    """WebSocket のヘッダー(str キー)からクライアントIPを決める。"""
    peer = websocket.client.host if websocket.client else None
    return _resolve_client_ip(
        peer,
        cf_header=websocket.headers.get('cf-connecting-ip'),
        xff=websocket.headers.get('x-forwarded-for'),
        real=websocket.headers.get('x-real-ip'),
    )


PROXYCHECK_API_KEY = os.environ.get('PROXYCHECK_API_KEY', '')
_PROXY_CHECK_CACHE = {}
_PROXY_CACHE_TTL = 60 * 60 * 24


async def is_proxy_or_vpn(ip):
    """proxycheck.io でプロキシ/VPN判定する。
    旧実装は同期 httpx.get で、呼び出し側が run_in_threadpool に載せていた。
    共有 AsyncClient を使う非同期関数に変更し、スレッドを消費しないようにする。"""
    if not ip:
        return False
    cached = _PROXY_CHECK_CACHE.get(ip)
    now = time.time()
    if cached and (now - cached["checked_at"] < _PROXY_CACHE_TTL):
        return cached["is_proxy"]

    is_proxy = False
    try:
        params = {"vpn": "1", "asn": "0", "risk": "1"}
        if PROXYCHECK_API_KEY:
            params["key"] = PROXYCHECK_API_KEY
        if _http_client is None:
            return False
        resp = await _http_client.get(
            f"https://proxycheck.io/v2/{ip}", params=params,
            timeout=httpx.Timeout(3.0, connect=2.5)
        )
        data = resp.json()
        info = data.get(ip, {})
        if info.get("proxy") == "yes":
            is_proxy = True
        elif info.get("risk") is not None and int(info.get("risk", 0)) >= 66:
            is_proxy = True
    except Exception as e:
        print(f"プロキシ判定APIエラー: {e}")
        is_proxy = False

    _PROXY_CHECK_CACHE[ip] = {"is_proxy": is_proxy, "checked_at": now}
    # 定期掃除(2分間隔)を待たずに、その場で上限を守る。上限を超えたら古いものから捨てる。
    if len(_PROXY_CHECK_CACHE) > 20000:
        for k in [k for k, v in _PROXY_CHECK_CACHE.items() if now - v.get("checked_at", 0) > _PROXY_CACHE_TTL]:
            _PROXY_CHECK_CACHE.pop(k, None)
        if len(_PROXY_CHECK_CACHE) > 20000:
            for k in sorted(_PROXY_CHECK_CACHE, key=lambda x: _PROXY_CHECK_CACHE[x].get("checked_at", 0))[:len(_PROXY_CHECK_CACHE) - 10000]:
                _PROXY_CHECK_CACHE.pop(k, None)
    return is_proxy


def ban_ip_key(ip):
    """IPv6は端末が /64 の中でアドレスを自由に変えられるため、/64単位で扱う。IPv4はそのまま。"""
    if not ip or ':' not in ip:
        return ip
    try:
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    except ValueError:
        return ip


async def is_banned_ip(ip):
    if not ip:
        return False
    # 全リクエストがここを通るため、D1往復を削る目的で「非BAN」だけ30秒キャッシュする。
    cached_at = _BANNED_IP_CACHE.get(ip)
    if cached_at is not None and time.time() - cached_at < _BANNED_IP_CACHE_TTL:
        return False
    try:
        keys = [ip]
        net_key = ban_ip_key(ip)
        if net_key != ip:
            keys.append(net_key)
        placeholders = ",".join("?" * len(keys))
        res = await execute_query(
            f"SELECT 1 FROM banned_ips WHERE ip_address IN ({placeholders})", keys
        )
        if not res:
            _BANNED_IP_CACHE[ip] = time.time()
        return len(res) > 0
    except Exception as e:
        print(f"BANチェックエラー: {e}")
        return False


async def is_banned_token(token):
    """cookie(user_bbs_token)単位のBAN。IPを変えても同じブラウザなら弾く。"""
    if not token or len(token) > 100:
        return False
    cached_at = _BANNED_TOKEN_CACHE.get(token)
    if cached_at is not None and time.time() - cached_at < _BANNED_IP_CACHE_TTL:
        return False
    try:
        res = await execute_query("SELECT 1 FROM banned_tokens WHERE token = ?", [token])
        if not res:
            _BANNED_TOKEN_CACHE[token] = time.time()
        return len(res) > 0
    except Exception as e:
        print(f"トークンBANチェックエラー: {e}")
        return False


async def is_banned_member_public_id(public_id):
    if not public_id:
        return False
    try:
        res = await execute_query("SELECT * FROM banned_members WHERE public_id = ?", [public_id])
        return len(res) > 0
    except Exception as e:
        print(f"会員BANチェックエラー: {e}")
        return False


# =========================
# 強化BAN(ゲスト向け)
#   識別子を3系統持ち、どれか1つでも一致すれば同一人物として扱う。
#     ① user_bbs_token cookie  ② bbs_dev cookie(別名の2本目)  ③ IP(IPv6は/64) + 端末特徴ハッシュ
#   ・①②が一致 → その人で確実。全アクセスを遮断し、持っている他の識別子も自動でBANに紐づける
#     (別回線に移っても、cookieを消しても、残った識別子から芋づる式に塞がる)
#   ・③だけ一致(cookieを全消し/シークレットの場合) → 同一回線に同型端末の無関係な人がいる可能性があるため、
#     閲覧は許可し「書き込み系リクエスト」だけを止める。この場合は他人を巻き込まないよう自動紐づけはしない
#   ・④ ブラウザ側 static/bbs_fp.js が作る端末フィンガープリント(bbs_fp cookie)。cookieを全消ししてもIPを変えても再計算されて付く。
#     珍しい値のときだけBANに使い、③と同じく書き込み系だけを止める(誤爆防止)
#   ・IP単独のBANは新規には作らない(モバイル回線の共有で無関係な人を巻き込むため)
# =========================
BAN_DEV_COOKIE = 'bbs_dev'
BAN_COOKIE_MAX_AGE = 60 * 60 * 24 * 365 * 10
# static/bbs_fp.js がブラウザ側で作る端末フィンガープリント(cookie名)。cookieを消しても再計算されて付く
BAN_FP_COOKIE = 'bbs_fp'
_FP_RE = re.compile(r'^[0-9a-f]{32}$')
# フィンガープリントは同機種の端末で一致しうるため、「BAN済み以外でこのfpを使ったことのある別cookieの数」が
# この値以下の“珍しいfp”のときだけBANに使う(同機種の無関係な人を巻き込まないための歯止め)
BAN_FP_MAX_OTHER_TOKENS = 2
# 識別子が何も取れない古いレス等のときだけ、従来どおりIP単独BANにフォールバックするか
BAN_FALLBACK_IP_ONLY = True
_BANNED_VISITOR_CACHE = {}   # 「BANではない」と判定した識別子の組 -> 判定時刻
_BIND_THROTTLE = {}          # 紐づけ処理の連打防止
_BAN_MESSAGE = "あなたはアクセス禁止（BAN）されています。"


def get_device_hash(headers) -> str:
    """ブラウザが毎回送ってくるヘッダから作る端末特徴。cookieを消しても変わらない。"""
    parts = [
        headers.get('user-agent', ''),
        headers.get('accept-language', ''),
        headers.get('sec-ch-ua', ''),
        headers.get('sec-ch-ua-platform', ''),
        headers.get('sec-ch-ua-mobile', ''),
    ]
    return hashlib.sha256('|'.join(parts).encode('utf-8', 'ignore')).hexdigest()[:32]


def _valid_token(t) -> bool:
    return bool(t) and len(t) <= 100


def get_fp(cookies):
    fp = cookies.get(BAN_FP_COOKIE)
    return fp if fp and _FP_RE.match(fp) else None


async def _ban_fp_if_rare(fp, reason):
    """珍しいfpのときだけ banned_fps に入れる。戻り値: 入れたか。"""
    if not fp or not _FP_RE.match(fp):
        return False
    rows = await execute_query(
        "SELECT COUNT(DISTINCT visitor_token) AS n FROM replies "
        "WHERE fp = ? AND visitor_token IS NOT NULL "
        "AND visitor_token NOT IN (SELECT token FROM banned_tokens)", [fp]
    )
    n = (rows[0].get('n') if rows else 0) or 0
    if n > BAN_FP_MAX_OTHER_TOKENS:
        return False
    await execute_query(
        "INSERT OR IGNORE INTO banned_fps (fp, reason, banned_at) VALUES (?, ?, ?)",
        [fp, reason, datetime.utcnow().isoformat()]
    )
    return True


async def _check_ban_identity(ip, token, dev_token, device_hash, is_write: bool, fp=None):
    """戻り値: 'token' / 'ip' / 'pair' / 'fp' / None"""
    cache_key = (ip, token, dev_token, device_hash, is_write, fp)
    cached_at = _BANNED_VISITOR_CACHE.get(cache_key)
    if cached_at is not None and time.time() - cached_at < _BANNED_IP_CACHE_TTL:
        return None
    tokens = [t for t in (token, dev_token) if _valid_token(t)]
    try:
        async def _tok():
            if not tokens:
                return []
            ph = ",".join("?" * len(tokens))
            return await execute_query(f"SELECT 1 FROM banned_tokens WHERE token IN ({ph})", tokens)

        async def _pair():
            if not (ip and device_hash):
                return []
            return await execute_query(
                "SELECT 1 FROM banned_devices WHERE ip_key = ? AND device_hash = ?",
                [ban_ip_key(ip), device_hash]
            )

        async def _fp():
            if not fp:
                return []
            return await execute_query("SELECT 1 FROM banned_fps WHERE fp = ?", [fp])

        tok_res, pair_res, fp_res, ip_hit = await asyncio.gather(_tok(), _pair(), _fp(), is_banned_ip(ip))
        if tok_res:
            return 'token'
        if ip_hit:
            return 'ip'
        if is_write and pair_res:
            return 'pair'
        if is_write and fp_res:
            return 'fp'
        if not pair_res and not fp_res:
            _BANNED_VISITOR_CACHE[cache_key] = time.time()
        return None
    except Exception as e:
        print(f"BANチェックエラー: {e}")
        return None


async def _bind_banned_identity(ip, token, dev_token, device_hash, reason='linked', fp=None):
    """BAN済みの人が持っている識別子を、まだBANに入っていないものも含めて全部BANに紐づける。"""
    now_iso = datetime.utcnow().isoformat()
    try:
        for t in (token, dev_token):
            if _valid_token(t):
                await execute_query(
                    "INSERT OR IGNORE INTO banned_tokens (token, reason, banned_at) VALUES (?, ?, ?)",
                    [t, reason, now_iso]
                )
                _BANNED_TOKEN_CACHE.pop(t, None)
        if ip and device_hash:
            await execute_query(
                "INSERT OR IGNORE INTO banned_devices (ip_key, device_hash, reason, banned_at) VALUES (?, ?, ?, ?)",
                [ban_ip_key(ip), device_hash, reason, now_iso]
            )
        await _ban_fp_if_rare(fp, reason)
        _BANNED_VISITOR_CACHE.clear()
    except Exception as e:
        print(f"BAN紐づけエラー: {e}")


def _schedule_bind(ip, token, dev_token, device_hash, fp=None):
    key = (token, dev_token, ban_ip_key(ip) if ip else None, fp)
    now = time.time()
    if now - _BIND_THROTTLE.get(key, 0) < 300:
        return
    _BIND_THROTTLE[key] = now
    asyncio.create_task(_bind_banned_identity(ip, token, dev_token, device_hash, 'linked', fp))


async def check_visitor_ban(request: Request, client_ip=None):
    """セッション不要のBAN判定(ミドルウェア用)。紐づけも行う。"""
    ip = client_ip or get_client_ip(request)
    token = request.cookies.get('user_bbs_token')
    dev_token = request.cookies.get(BAN_DEV_COOKIE)
    device_hash = get_device_hash(request.headers)
    is_write = request.method not in ('GET', 'HEAD', 'OPTIONS')
    fp = get_fp(request.cookies)
    hit = await _check_ban_identity(ip, token, dev_token, device_hash, is_write, fp)
    if hit == 'token':
        _schedule_bind(ip, token, dev_token, device_hash, fp)
    return hit


async def is_banned_request(request: Request, client_ip) -> bool:
    if await check_visitor_ban(request, client_ip):
        return True
    public_id = await get_member_public_id(request)
    if public_id and await is_banned_member_public_id(public_id):
        return True
    return False


async def ws_is_banned(websocket: WebSocket) -> bool:
    ip = _ip_from_ws(websocket)
    token = websocket.cookies.get('user_bbs_token')
    dev_token = websocket.cookies.get(BAN_DEV_COOKIE)
    device_hash = get_device_hash(websocket.headers)
    fp = get_fp(websocket.cookies)
    hit = await _check_ban_identity(ip, token, dev_token, device_hash, False, fp)
    if hit == 'token':
        _schedule_bind(ip, token, dev_token, device_hash, fp)
    if hit:
        return True
    try:
        public_id = websocket.session.get('member_public_id')
        if public_id and await is_banned_member_public_id(public_id):
            return True
    except Exception:
        pass
    return False


# ---------------------------------------------------------------------
# サイレントBAN: 対象者の書き込みは「保存も配信もせず」、本人の画面にだけ投稿できたように見せる。
#   識別子: user_bbs_token / bbs_dev の2本のcookie と 会員public_id。どれか1つ一致すれば対象で、残りも自動で紐づく。
#   負荷: 判定は書き込み時だけ。同じ識別子の組は15秒キャッシュ(正常な人も含めて15秒に1回しかDBを引かない)。
# ---------------------------------------------------------------------
_SHADOW_CACHE = {}        # キー集合 -> (結果, 時刻)
_SHADOW_CACHE_TTL = 15    # 秒。複数workerの間で反映が最大この秒数ずれる
_SHADOW_LAST = {}         # 識別子 -> 最後に偽レスを返した時刻(連打で偽レス生成のクエリを増幅させないため)
_SHADOW_MIN_INTERVAL = 2.0   # 通常の投稿ペース(flood_guard.REPLY_MIN_INTERVAL)と同じにして、挙動を揃える


def _shadow_keys(token, dev_token, public_id):
    ks = []
    if _valid_token(token):
        ks.append(f't:{token}')
    if _valid_token(dev_token):
        ks.append(f'd:{dev_token}')
    if public_id and public_id != 'STAFF':
        ks.append(f'm:{public_id}')
    return ks


async def _shadow_add(keys, reason, days=None, expires_at=None, auto=False, cascade=False):
    """days を指定すると、その日数でBANが自動的に切れる(自動サイレントBANの誤爆対策)。指定なしは無期限。
    auto=True(自動BAN・紐づけ)のときは、すでにある無期限BAN(管理者が手動で付けたもの)を期限つきに上書きしない。"""
    now = datetime.utcnow()
    if expires_at is None and days:
        expires_at = (now + timedelta(days=days)).isoformat()
    for k in keys:
        if auto:
            await execute_query(
                "INSERT OR IGNORE INTO shadow_bans (shadow_key, reason, banned_at, expires_at) VALUES (?, ?, ?, ?)",
                [k, reason, now.isoformat(), expires_at])
            # 期限つきの既存BANだけ更新(無期限は触らない)
            await execute_query(
                "UPDATE shadow_bans SET reason = ?, banned_at = ?, expires_at = ? "
                "WHERE shadow_key = ? AND expires_at IS NOT NULL",
                [reason, now.isoformat(), expires_at, k])
        else:
            await execute_query(
                "INSERT OR REPLACE INTO shadow_bans (shadow_key, reason, banned_at, expires_at) VALUES (?, ?, ?, ?)",
                [k, reason, now.isoformat(), expires_at])
    _SHADOW_CACHE.clear()
    if cascade:
        _spawn(_shadow_cascade(keys, reason, expires_at))


def _shadow_reason_is_manual(reason) -> bool:
    """運営が手でかけたBAN(管理者・治安維持部)の理由か。連鎖分は元の理由で判断する。"""
    r = reason or ''
    if r.startswith('cascade:'):
        r = r[len('cascade:'):]
    return r.startswith('reply_id=') or r.startswith('dash|')


SHADOW_LINK_DAYS = 3      # 紐づけで付いた分の有効期間。元のBANが続いていて、その端末が使われるたびに延びる


async def is_shadow_banned(token, dev_token, public_id, trust_member=False) -> bool:
    """trust_member=True(試用期間を過ぎたログイン会員)のときは、自動判定で端末(cookie)に付いたBANを無視する。
    同じ端末を使った別の人の分で、会員本人の書き込みが消えないようにするため。会員ID自体のBANと、運営が手でかけたBANは有効。"""
    ks = _shadow_keys(token, dev_token, public_id)
    if not ks:
        return False
    ck, now = (tuple(ks), bool(trust_member)), time.time()
    c = _SHADOW_CACHE.get(ck)
    if c and now - c[1] < _SHADOW_CACHE_TTL:
        return c[0]
    try:
        ph = ",".join("?" * len(ks))
        all_rows = await execute_query(
            f"SELECT shadow_key, reason, expires_at FROM shadow_bans WHERE shadow_key IN ({ph}) "
            "AND (expires_at IS NULL OR expires_at > ?)", ks + [datetime.utcnow().isoformat()]) or []
    except Exception as e:
        print(f"サイレントBAN判定エラー: {e}")
        return False
    rows = all_rows
    if trust_member:
        rows = [r for r in all_rows if r['shadow_key'].startswith('m:') or _shadow_reason_is_manual(r.get('reason'))]
    hit = bool(rows)
    if hit:
        # 片方のcookieを作り直されても追えるよう、まだ入っていない識別子を紐づける。
        # 紐づけ・連鎖で付いた行を元にしてはさらに広げない(BANが人から人へ連鎖的に広がるのを防ぐ)。
        origin = [r for r in rows if (r.get('reason') or '') != 'linked' and not (r.get('reason') or '').startswith('cascade:')]
        have = {r['shadow_key'] for r in all_rows}
        missing = [k for k in ks if k not in have and not (trust_member and k.startswith('m:'))]
        if origin and missing:
            cap = (datetime.utcnow() + timedelta(days=SHADOW_LINK_DAYS)).isoformat()
            exps = [r['expires_at'] for r in origin if r.get('expires_at')]
            exp = min(cap, max(exps)) if len(exps) == len(origin) else cap
            asyncio.create_task(_shadow_add(missing, 'linked', expires_at=exp, auto=True))
    elif random.random() < 0.01:
        # 期限切れの行を時々まとめて消す
        asyncio.create_task(execute_query(
            "DELETE FROM shadow_bans WHERE expires_at IS NOT NULL AND expires_at < ?", [datetime.utcnow().isoformat()]))
    if len(_SHADOW_CACHE) > 5000:
        _SHADOW_CACHE.clear()
    _SHADOW_CACHE[ck] = (hit, now)
    return hit


# ---------------------------------------------------------------------
# 連鎖サイレントBAN: BANした端末(cookie)と「つながっている」会員も、まとめてサイレントBANにする。
#   つながり: ①その端末で登録された会員(users.reg_token / reg_dev)
#             ②その端末から書き込んだことがある会員(replies.visitor_token / visitor_dev の poster_public_id)  ← 古い会員もここで拾う
#   巻き込みへの備え:
#     ・1段階だけ。連鎖した会員のさらに先(その人の別の端末など)には広げない
#     ・つながる会員が CASCADE_MAX_MEMBERS 人を超えたら、共有PC(学校・ネットカフェ等)の疑いがあるので連鎖しない
#     ・スタッフは対象外 / 連鎖分は最長 CASCADE_DAYS 日で自動的に切れる / 手動の無期限BANは上書きしない
#     ・理由は 'cascade:元の理由' として残るので、管理画面(/admin/shadow_bans)で見分けて個別に解除できる
# ---------------------------------------------------------------------
CASCADE_MAX_MEMBERS = 3
CASCADE_DAYS = 7
_BG_TASKS = set()


def _spawn(coro):
    t = asyncio.create_task(coro)
    _BG_TASKS.add(t)
    t.add_done_callback(_BG_TASKS.discard)


async def _shadow_cascade(keys, reason, expires_at=None):
    try:
        tokens = [k[2:] for k in keys if k.startswith('t:')]
        devs = [k[2:] for k in keys if k.startswith('d:')]
        own = {k[2:] for k in keys if k.startswith('m:')}
        if not tokens and not devs:
            return

        def clause(col_t, col_d):
            parts, ps = [], []
            if tokens:
                parts.append(f"{col_t} IN ({','.join('?' * len(tokens))})")
                ps += tokens
            if devs:
                parts.append(f"{col_d} IN ({','.join('?' * len(devs))})")
                ps += devs
            return '(' + ' OR '.join(parts) + ')', ps

        cu, pu = clause('reg_token', 'reg_dev')
        cr, pr = clause('visitor_token', 'visitor_dev')
        rows = await execute_query(
            f"SELECT public_id AS pid FROM users WHERE public_id IS NOT NULL AND {cu} "
            f"UNION SELECT poster_public_id FROM replies WHERE poster_public_id IS NOT NULL AND {cr}",
            pu + pr) or []
        related = {next(iter(r.values())) for r in rows} - own - {'STAFF'}
        if not related:
            return
        if len(related) > CASCADE_MAX_MEMBERS:
            print(f"[連鎖サイレントBAN] 共有端末の疑いで中止: 関連会員{len(related)}人 reason={reason}")
            return
        # スタッフは巻き込まない
        ph = ",".join("?" * len(related))
        staff = await execute_query(
            f"SELECT public_id, role FROM users WHERE public_id IN ({ph})", list(related)) or []
        for u in staff:
            if u.get('role') and u.get('role') != 'user':
                related.discard(u['public_id'])
        if not related:
            return
        cap = (datetime.utcnow() + timedelta(days=CASCADE_DAYS)).isoformat()
        exp = min(cap, expires_at) if expires_at else cap
        await _shadow_add([f'm:{p}' for p in sorted(related)], f'cascade:{reason}', expires_at=exp, auto=True)
        print(f"[連鎖サイレントBAN] reason={reason} members={len(related)}")
    except Exception as e:
        print(f"連鎖サイレントBANエラー: {e}")


async def _shadow_post_response(request, thread_id, author_input, content, user_id, poster_public_id):
    """保存も配信もせず、「投稿できた」ように見える偽のレスだけを返す。"""
    # 連打されても偽レス生成(DBクエリ)が増えないよう、通常と同じ最短間隔(2秒)で止める。メッセージも本物と同じ。
    now = time.time()
    last = max((_SHADOW_LAST.get(k, 0) for k in _shadow_keys(
        request.cookies.get('user_bbs_token'), request.cookies.get(BAN_DEV_COOKIE), poster_public_id)), default=0)
    if now - last < _SHADOW_MIN_INTERVAL:
        w = int(_SHADOW_MIN_INTERVAL - (now - last)) + 1
        return json_resp({"success": False, "error": f"連続投稿はできません。{w}秒お待ちください。", "retry_after": w}, 429)
    if len(_SHADOW_LAST) > 5000:
        _SHADOW_LAST.clear()
    for k in _shadow_keys(request.cookies.get('user_bbs_token'), request.cookies.get(BAN_DEV_COOKIE), poster_public_id):
        _SHADOW_LAST[k] = now

    tasks = [
        execute_query("SELECT ip_address, user_id FROM threads WHERE id = ?", [thread_id]),
        execute_query("SELECT COALESCE(MAX(post_num), 0) as cnt FROM replies WHERE thread_id = ?", [thread_id]),
    ]
    if poster_public_id:
        tasks.append(get_member_icon_path(request))
    res = await asyncio.gather(*tasks, return_exceptions=True)

    content_str = re.sub(r'(https?://[^\s<>]+)',
                         r'<a href="\1" target="_blank" style="color: #38bdf8; text-decoration: underline;">\1</a>', content)
    content_str = re.sub(r'&gt;&gt;(\d+)|>>(\d+)',
                         r'<a href="#post-\1\2" class="post-anchor" onclick="scrollToPost(\1\2); return false;">&gt;&gt;\1\2</a>',
                         content_str)

    fake = {
        'id': -int(time.time() * 1000),     # 負のID: 本物のレスと衝突しない・新着取得のafter_idにも影響しない
        'thread_id': thread_id,
        'author': author_input,
        'content': content_str,
        'date': (datetime.utcnow() + timedelta(hours=9)).strftime('%Y-%m-%d %H:%M:%S'),
        'user_id': user_id,
        'is_admin': 0, 'role': None, 'image_url': '',
        'poster_public_id': poster_public_id,
        'is_op': False, 'post_num': None, 'icon_path': None,
    }
    if not isinstance(res[0], Exception) and res[0]:
        op_user_id = resolve_op_user_id(res[0][0])
        fake['is_op'] = bool(op_user_id) and user_id == op_user_id
    if not isinstance(res[1], Exception) and res[1]:
        fake['post_num'] = res[1][0]['cnt'] + 1
    if poster_public_id and len(res) > 2 and not isinstance(res[2], Exception):
        fake['icon_path'] = res[2]
    try:
        await _attach_reply_fonts([fake])   # 購入フォントも本物と同じように反映(これが無いと気づかれる)
    except Exception:
        pass
    return {"success": True, "reply": fake}


# ---------------------------------------------------------------------
# 試用期間: 登録したばかりの会員は、まだ「常連」として扱わない(flood_guard の新規端末と同じ枠で絞る)。
#   昇格条件: 登録から PROBATION_MIN_AGE 秒たち、かつ「保存された書き込み」が PROBATION_MIN_POSTS 件以上。
#   ただし登録から PROBATION_FREE_DAYS 日たてば、書き込みが少なくても昇格(読むだけの人・既存の古い会員を巻き込まない)。
# ---------------------------------------------------------------------
PROBATION_MIN_AGE = 30 * 60
PROBATION_MIN_POSTS = 3
PROBATION_FREE_DAYS = 3

# 自動サイレントBAN: flood_guard が「ほぼ確実にボット」と判定したとき、その端末・会員を一定日数サイレントBANにする。
# 期限つきなので、誤爆しても自然に解ける。
_AUTO_SHADOW_ALL = {'gibberish': 7}        # 理由 -> 日数
_AUTO_SHADOW_NEED = {'gibberish': 5}       # この回数、続いたときだけBANにする(それまでは通常の拒否)
_AUTO_SHADOW_HIT_WINDOW = 1800.0
_AUTO_SHADOW_HITS = {}

# 登録の量産対策。主役は「端末(cookie)ごと」の上限で、IPごとの上限は共有IP(企業・学校のプロキシ、携帯回線のCGNAT、VPN)で
# 無関係な人が大勢いる前提で、ボットの一斉登録だけに当たるよう大きく取っている。
REG_PER_DEVICE_DAY = 3
REG_PER_IP_HOUR = 15
REG_PER_IP_DAY = 40


def _parse_utc(s):
    dt = datetime.fromisoformat(str(s).replace('Z', '+00:00').replace(' ', 'T'))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def member_is_seasoned(request: Request, public_id) -> bool:
    """試用期間を過ぎた会員か。一度通ればセッションに覚えるので、DBを引くのは昇格前の会員の書き込み時だけ。"""
    if not public_id:
        return False
    if request.session.get('member_seasoned') == public_id:
        return True
    ok = False
    try:
        rows = await execute_query("SELECT created_at FROM users WHERE public_id = ?", [public_id])
        if not rows or not rows[0].get('created_at'):
            ok = True     # 登録日が分からない古い会員は常連扱い
        else:
            age = (datetime.now(timezone.utc) - _parse_utc(rows[0]['created_at'])).total_seconds()
            if age < PROBATION_MIN_AGE:
                return False
            if age >= PROBATION_FREE_DAYS * 86400:
                ok = True
            else:
                cnt = await execute_query(
                    "SELECT COUNT(*) AS cnt FROM (SELECT 1 FROM replies WHERE poster_public_id = ? LIMIT ?)",
                    [public_id, PROBATION_MIN_POSTS])
                ok = bool(cnt) and cnt[0]['cnt'] >= PROBATION_MIN_POSTS
    except Exception as e:
        print(f"試用期間の判定エラー: {e}")
        return True       # 障害時に会員全員の書き込みを絞らないよう、通す側に倒す
    if ok:
        request.session['member_seasoned'] = public_id
    return ok


def _auto_shadow_forgive(request: Request, poster_public_id):
    """普通に投稿が通ったら、その端末の検知回数を1つ減らす(たまに引っかかった人が積み上がらないように)。"""
    if not _AUTO_SHADOW_HITS:
        return
    for k in _shadow_keys(request.cookies.get('user_bbs_token'), request.cookies.get(BAN_DEV_COOKIE), poster_public_id):
        for reason in _AUTO_SHADOW_ALL:
            dq = _AUTO_SHADOW_HITS.get((reason, k))
            if dq:
                dq.popleft()
                if not dq:
                    _AUTO_SHADOW_HITS.pop((reason, k), None)


async def _maybe_auto_shadow(request: Request, flood, poster_public_id, seasoned) -> bool:
    days = _AUTO_SHADOW_ALL.get(flood.reason)
    if days is None:
        return False
    if poster_public_id and seasoned:
        return False        # 試用期間を過ぎた会員は、通常の拒否だけにとどめる
    ks = _shadow_keys(request.cookies.get('user_bbs_token'), request.cookies.get(BAN_DEV_COOKIE), poster_public_id)
    if not ks:
        return False
    now = time.time()
    n = 0
    for k in ks:
        dq = _AUTO_SHADOW_HITS.setdefault((flood.reason, k), deque())
        while dq and now - dq[0] > _AUTO_SHADOW_HIT_WINDOW:
            dq.popleft()
        dq.append(now)
        n = max(n, len(dq))
    if len(_AUTO_SHADOW_HITS) > 5000:
        _AUTO_SHADOW_HITS.clear()
    if n < _AUTO_SHADOW_NEED.get(flood.reason, 1):
        return False
    await _shadow_add(ks, f'auto:{flood.reason}', days=days, auto=True)
    print(f"[自動サイレントBAN] reason={flood.reason} days={days} keys={len(ks)}")
    return True


async def _register_rate_exceeded(request: Request, ip) -> bool:
    """同じ端末・IPから24時間に作られたアカウント数が上限を超えているか(DBで数えるので複数workerでも正しい)。"""
    tok, dev = request.cookies.get('user_bbs_token'), request.cookies.get(BAN_DEV_COOKIE)
    devices = [t for t in (tok, dev) if _valid_token(t)]
    try:
        if devices:
            ph = ",".join("?" * len(devices))
            rows = await execute_query(
                f"SELECT COUNT(*) AS cnt FROM users WHERE (reg_token IN ({ph}) OR reg_dev IN ({ph})) "
                "AND created_at > datetime('now', '-1 day')", devices + devices)
            if rows and rows[0]['cnt'] >= REG_PER_DEVICE_DAY:
                return True
        if ip:
            rows = await execute_query(
                "SELECT SUM(created_at > datetime('now', '-1 hour')) AS h, COUNT(*) AS d FROM users "
                "WHERE reg_ip = ? AND created_at > datetime('now', '-1 day')", [ban_ip_key(ip)])
            if rows and ((rows[0]['h'] or 0) >= REG_PER_IP_HOUR or (rows[0]['d'] or 0) >= REG_PER_IP_DAY):
                return True
    except Exception as e:
        print(f"登録数の確認エラー: {e}")
    return False


# ---------------------------------------------------------------------
# 通報による自動サイレントBAN: 「荒らし」の通報が、別々の会員から一定数たまった書き込みの投稿者をサイレントBANにする。
#   誤爆・組織的な通報(ブリガディング)への備え:
#     ・通報者は会員のみ(/api/report の仕様)。登録から REPORT_REPORTER_MIN_AGE 以上たった会員の通報だけ数える
#     ・同じ端末で作られた会員の通報は1人として数える(アカウント量産による水増しを防ぐ)
#     ・投稿者本人・本人と同じ端末で登録された会員の通報は数えない
#     ・管理者が却下した通報は数えない / スタッフは対象外
#     ・BANは REPORT_SHADOW_DAYS 日で自動的に切れる。管理画面の通報は未対応のまま残るので、運営が確認・解除できる
# ---------------------------------------------------------------------
REPORT_TROLL_THRESHOLD = 3        # 何人の会員から通報されたらBANにするか
REPORT_WINDOW = '-1 day'          # この期間内の通報だけ数える(SQLiteのdatetime修飾子)
REPORT_REPORTER_MIN_AGE = '-1 day'   # 通報者のアカウントがこれより前に作られていること
REPORT_SHADOW_DAYS = 3


async def _auto_shadow_from_reports(reply_id) -> bool:
    rows = await execute_query(
        "SELECT poster_public_id, visitor_token, visitor_dev, role, user_id FROM replies WHERE id = ?", [reply_id])
    if not rows:
        return False
    p = rows[0]
    if p.get('role') or p.get('user_id') == 'STAFF':
        return False
    keys = _shadow_keys(p.get('visitor_token'), p.get('visitor_dev'), p.get('poster_public_id'))
    if not keys:
        return False
    res = await execute_query(
        "SELECT COUNT(DISTINCT COALESCE(u.reg_dev, u.reg_token, 'u' || u.id)) AS cnt "
        "FROM reports r "
        "JOIN replies p ON p.id = CAST(r.target_id AS INTEGER) "
        "JOIN users u ON u.id = r.reporter_id "
        "WHERE r.target_type = 'reply' AND r.reason = 'troll' AND r.status != 'rejected' "
        f"AND r.created_at > datetime('now', '{REPORT_WINDOW}') "
        f"AND u.created_at < datetime('now', '{REPORT_REPORTER_MIN_AGE}') "
        "AND (p.visitor_token = ? OR p.visitor_dev = ? OR p.poster_public_id = ?) "
        "AND (u.public_id IS NULL OR u.public_id != COALESCE(?, '')) "
        "AND (u.reg_token IS NULL OR u.reg_token != COALESCE(?, '')) "
        "AND (u.reg_dev IS NULL OR u.reg_dev != COALESCE(?, ''))",
        [p.get('visitor_token'), p.get('visitor_dev'), p.get('poster_public_id'),
         p.get('poster_public_id'), p.get('visitor_token'), p.get('visitor_dev')])
    if not res or (res[0].get('cnt') or 0) < REPORT_TROLL_THRESHOLD:
        return False
    await _shadow_add(keys, f'report:troll(reply={reply_id})', days=REPORT_SHADOW_DAYS, auto=True)
    print(f"[通報による自動サイレントBAN] reply={reply_id} reporters={res[0]['cnt']} days={REPORT_SHADOW_DAYS}")
    return True


def _set_id_cookies(response, request: Request, cookies: dict):
    secure = request.url.scheme == 'https'
    for k, v in cookies.items():
        response.set_cookie(k, v, max_age=BAN_COOKIE_MAX_AGE, httponly=True,
                            samesite='lax', secure=secure)


def _response_sets_cookie(response, name: str) -> bool:
    prefix = (name + '=').encode()
    for k, v in response.raw_headers:
        if k.lower() == b'set-cookie' and v.startswith(prefix):
            return True
    return False


# --- 運営メンバーの役職と在席 -----------------------------------------------
STAFF_CACHE_TTL = 10.0       # DB画面などで直接 role を変えた場合も、この秒数で反映される
STAFF_ONLINE_TTL = 120.0
_staff_cache: dict = {}      # user_id -> users の行
_staff_cache_at = 0.0
_staff_seen: dict = {}       # user_id -> 最後にアクセスがあった時刻(time.time)。再起動で消える


async def _load_staff(force: bool = False) -> dict:
    global _staff_cache, _staff_cache_at
    if not force and _staff_cache and time.monotonic() - _staff_cache_at < STAFF_CACHE_TTL:
        return _staff_cache
    rows = await execute_query(
        "SELECT id, username, public_id, role FROM users "
        "WHERE role IS NOT NULL AND role != '' AND role != 'user'")
    # execute_query は失敗しても [] を返す。管理者は必ずいるので、空なら読み込み失敗とみなして前の内容を使う
    if rows:
        _staff_cache = {r['id']: r for r in rows}
        _staff_cache_at = time.monotonic()
    return _staff_cache


async def _sync_staff_session(session) -> None:
    staff = await _load_staff()
    if not staff:
        return
    row = staff.get(session.get('member_id'))
    if row:
        _staff_seen[row['id']] = time.time()
        if session.get('staff_role') != row['role'] or session.get('staff_id') != row['id']:
            session['staff_id'] = row['id']
            session['staff_role'] = row['role']
            session['staff_name'] = row['username']
    elif session.get('staff_role'):
        for k in ('staff_id', 'staff_role', 'staff_name'):
            session.pop(k, None)


def get_staff_role(request: Request):
    return request.session.get('staff_role')



BOARD_MANAGER_ROLES = ['admin', 'sub_admin']

# --- 管理ダッシュボード(/admin)の権限 -------------------------------------------
# 治安維持部(dev)に与える権限は、この2つの集合だけで決まる。
#   DASHBOARD_ROLES      … ダッシュボード(通報一覧・アクセス解析)を開ける / 通報の対応状況を変えられる
#   BOARD_MANAGER_ROLES  … 上に加えて、レス・スレの削除とアカウントBANができる(admin / sub_admin のみ)
# DBの閲覧・編集(/admin/db)は admin_db.py 側で admin 専用のまま。ここには含めない。
# 治安維持部にも削除・BANを許したくなったら、DEV_CAN_MODERATE を True にする。
DASHBOARD_ROLES = ['admin', 'sub_admin', 'dev']
DEV_CAN_MODERATE = False


def can_manage_board(request: Request):
    return request.session.get('staff_role') in BOARD_MANAGER_ROLES


def can_access_dashboard(request: Request):
    return request.session.get('staff_role') in DASHBOARD_ROLES


def can_moderate_from_dashboard(request: Request):
    """ダッシュボードからの削除・BAN。"""
    role = request.session.get('staff_role')
    return role in BOARD_MANAGER_ROLES or (DEV_CAN_MODERATE and role == 'dev')


USERNAME_RE = re.compile(
    r'^[A-Za-z0-9_\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF\uFF66-\uFF9F]{2,20}$'
)
EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
TOKEN_EXPIRE_HOURS_VERIFY = 24
TOKEN_EXPIRE_HOURS_RESET = 1


async def get_current_member(request: Request):
    
    member_id = request.session.get('member_id')
    if not member_id:
        return None
    # 未キャッシュ時(初回)はどちらもD1往復が発生し得るため並列化しておく
    public_id, icon_path = await asyncio.gather(
        get_member_public_id(request),
        get_member_icon_path(request),
    )
    return {
        'id': member_id,
        'username': request.session.get('member_username'),
        'public_id': public_id,
        'icon_path': icon_path,
    }


def is_member_logged_in(request: Request) -> bool:
    return bool(request.session.get('member_id'))


async def _generate_public_id() -> str:

    for _ in range(5):
        candidate = secrets.token_hex(4)
        existing = await execute_query("SELECT id FROM users WHERE public_id = ?", [candidate])
        if not existing:
            return candidate
    return secrets.token_hex(6)


async def get_member_public_id(request: Request):
   
    if not is_member_logged_in(request):
        return None
    cached = request.session.get('member_public_id')
    if cached:
        return cached
    member_id = request.session.get('member_id')
    try:
        res = await execute_query("SELECT public_id FROM users WHERE id = ?", [member_id])
        if not res:
            # アカウントが削除済み(BAN等)。セッションを破棄してログアウト扱いにする。
            for k in ('member_id', 'member_username', 'member_public_id', 'member_icon_path',
                      'staff_id', 'staff_role', 'staff_name'):
                request.session.pop(k, None)
            return None
        public_id = res[0]['public_id']
        if not public_id:
            public_id = await _generate_public_id()
            await execute_query("UPDATE users SET public_id = ? WHERE id = ?", [public_id, member_id])
        request.session['member_public_id'] = public_id
        return public_id
    except Exception as e:
        print(f"public_id取得エラー: {e}")
        return None


async def get_member_icon_path(request: Request):
    """ログイン中の会員のアバターURLをセッションにキャッシュしつつ返す。
    レス投稿のたびにusersテーブルへ問い合わせるのを避けるための軽量キャッシュ。
    アバターを更新した際は profile_avatar_upload 側でこのキャッシュを更新する。
    """
    if not is_member_logged_in(request):
        return None
    if 'member_icon_path' in request.session:
        return request.session['member_icon_path']
    member_id = request.session.get('member_id')
    try:
        res = await execute_query("SELECT icon_path FROM users WHERE id = ?", [member_id])
        icon_path = res[0]['icon_path'] if res else None
    except Exception as e:
        print(f"icon_path取得エラー: {e}")
        icon_path = None
    request.session['member_icon_path'] = icon_path
    return icon_path


# =========================
# AdGem Offer Wall 連携
# =========================

async def get_or_create_adgem_player_id(member_id: int) -> str:
    """会員ごとに固定のAdGem player_idを発行/取得する。

    player_idは「推測されないランダムな値」にしておく(連番のuser.idをそのまま
    使うと、第三者が別ユーザーのplayer_idを類推してオファーウォールを開ける
    ようになってしまう)。AdGem側の要件に合わせ小文字英数字のみで生成する。
    """
    res = await execute_query("SELECT adgem_player_id FROM users WHERE id = ?", [member_id])
    existing = res[0]['adgem_player_id'] if res else None
    if existing:
        return existing

    for _ in range(5):
        candidate = secrets.token_hex(16)  # 32文字の小文字英数字
        dup = await execute_query("SELECT id FROM users WHERE adgem_player_id = ?", [candidate])
        if not dup:
            await execute_query("UPDATE users SET adgem_player_id = ? WHERE id = ?", [candidate, member_id])
            return candidate
    raise RuntimeError("adgem_player_idの生成に失敗しました(再試行上限に到達)")


async def _adgem_record_conversion_once(
    request_id, transaction_id, player_id, user_id, offer_id,
    amount, points_awarded, ip_address, raw_query
) -> bool:
    """postbackをrequest_id単位、かつtransaction_id単位でも1回だけ記録する。

    adgem_conversionsにはrequest_id(UNIQUE)とtransaction_id(UNIQUE、
    空文字/NULLは対象外)の両方に一意制約を張ってある。AdGemが同一postbackを
    再送する場合(最大31回)はrequest_idが同じになるはずだが、万一取引自体が
    別のrequest_idで再送されても、transaction_id側の制約で二重付与を防げる。

    execute_query()はエラーを内部で握りつぶして[]を返す仕様のため、
    「UNIQUE制約違反(=重複受信)」を判定するにはここだけ専用の低レベル
    実装にする必要がある。
    """
    conn = await _get_db_conn()
    async with _db_lock:
        try:
            await conn.execute(
                "INSERT INTO adgem_conversions "
                "(request_id, transaction_id, player_id, user_id, offer_id, amount, points_awarded, ip_address, raw_query) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [request_id, transaction_id, player_id, user_id, offer_id, amount, points_awarded, ip_address, raw_query]
            )
            await conn.commit()
            return True
        except aiosqlite.IntegrityError:
            # request_id重複 = AdGemからの同一postbackの再送。ポイント加算はスキップする。
            await conn.rollback()
            return False
        except Exception as e:
            await conn.rollback()
            print(f"AdGem postback記録エラー: {e}")
            return False


@app.get('/offerwall')
async def offerwall_page(request: Request):
    """ログイン会員向けのAdGem Offer Wall埋め込みページ。"""
    if not is_member_logged_in(request):
        return RedirectResponse(url='/login', status_code=303)

    public_id = await get_member_public_id(request)
    if public_id and await is_banned_member_public_id(public_id):
        return error_page("利用できません。", 403)

    if not ADGEM_APP_ID:
        return error_page("Offer Wallは現在準備中です。", 503)

    member_id = request.session.get('member_id')
    player_id = await get_or_create_adgem_player_id(member_id)

    points_res = await execute_query("SELECT points FROM users WHERE id = ?", [member_id])
    points = points_res[0]['points'] if points_res else 0

    return templates.TemplateResponse(request, 'offerwall.html', {
        'adgem_app_id': ADGEM_APP_ID,
        'adgem_player_id': player_id,
        'points': points,
    })


@app.get('/points')
async def points_page(request: Request):
    """ログイン会員向けの、ポイント残高・ポイント履歴確認ページ。

    残高・履歴の取得はいずれも points_service 経由で行う(広告機能から
    独立した汎用モジュール)。将来ポイントの付与経路が増えても、
    このページ側の実装には一切手を入れる必要がない。
    """
    if not is_member_logged_in(request):
        return RedirectResponse(url='/login')
    member_id = request.session.get('member_id')

    try:
        page = int(request.query_params.get('page', 1))
    except (TypeError, ValueError):
        page = 1
    if page < 1:
        page = 1
    per_page = 20
    offset = (page - 1) * per_page

    balance, history = await asyncio.gather(
        points_service.get_balance(member_id),
        points_service.get_history(member_id, limit=per_page, offset=offset),
    )
    for h in history:
        h['created_at'] = _to_jst_string(h.get('created_at'))
    has_next = len(history) == per_page

    return templates.TemplateResponse(request, 'points.html', {
        'points_balance': balance,
        'history': history,
        'current_page': page,
        'has_next': has_next,
    })


@app.get('/api/postbacks/adgem')
async def adgem_postback(request: Request):
    """AdGemからのServer Postback受信エンドポイント。

    AdGemダッシュボードのPostback URLに
    https://talk-ch.com/api/postbacks/adgem を設定し、以下のマクロを含めること:
    ?player_id={player_id}&amount={amount}&transaction_id={transaction_id}
    &offer_id={offer_id}&conversion_datetime={conversion_datetime}
    (request_id と verifier はPostback Key発行後、AdGem側が自動付与する)

    検証は2段階:
      1. (任意・推奨) 送信元IPがAdGemのホワイトリストIPと一致するか
      2. verifierパラメータ = HMAC-SHA256(このURLからverifierだけ除いたもの, Postback Key)
         が一致するか(必須。これが不一致のリクエストは絶対に処理しない)
    """
    client_ip = get_client_ip(request)

    if ADGEM_WHITELIST_IPS and client_ip not in ADGEM_WHITELIST_IPS:
        print(f"AdGem postback: 許可されていないIPからの受信を拒否しました ({client_ip})")
        return PlainTextResponse('forbidden', status_code=403)

    if not ADGEM_POSTBACK_SECRET_KEY:
        print("AdGem postback: ADGEM_POSTBACK_SECRET_KEY未設定のため受信を拒否しました")
        return PlainTextResponse('server not configured', status_code=500)

    query_pairs = parse_qsl(str(request.url.query), keep_blank_values=True)
    verifier = None
    filtered_params = []
    for key, value in query_pairs:
        if key == 'verifier':
            verifier = value
        else:
            filtered_params.append((key, value))

    if not verifier:
        print("AdGem postback: verifierパラメータがありません")
        return PlainTextResponse('missing verifier', status_code=403)

    # AdGemが署名を計算したのと同じURL(scheme+host+path+verifier以外のクエリ、
    # RFC3986でエンコード)を再構築してHMAC-SHA256を計算し、一致するか比較する。
    # AdGemダッシュボードに登録したPostback URLとscheme/host/pathが完全一致している
    # 必要がある(例: 末尾スラッシュの有無やhttp/httpsの違いでも不一致になる)。
    query_string = urlencode(filtered_params, quote_via=quote)
    url_without_verifier = f"{request.url.scheme}://{request.url.hostname}{request.url.path}"
    if query_string:
        url_without_verifier += f"?{query_string}"

    calculated_hash = hmac.new(
        ADGEM_POSTBACK_SECRET_KEY.encode('utf-8'),
        url_without_verifier.encode('utf-8'),
        hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(calculated_hash, verifier):
        print(f"AdGem postback: verifier不一致(不正な可能性) url={url_without_verifier}")
        return PlainTextResponse('invalid verifier', status_code=403)

    params = dict(filtered_params)
    player_id = (params.get('player_id') or '').strip()
    request_id = (params.get('request_id') or '').strip()
    transaction_id = params.get('transaction_id', '')
    offer_id = params.get('offer_id', '')

    if not player_id or not request_id:
        print(f"AdGem postback: player_idまたはrequest_idが欠落しています ({dict(filtered_params)})")
        return PlainTextResponse('missing required fields', status_code=400)

    try:
        amount = int(round(float(params.get('amount', '0') or '0')))
    except (TypeError, ValueError):
        amount = 0

    user_res = await execute_query("SELECT id FROM users WHERE adgem_player_id = ?", [player_id])
    if not user_res:
        print(f"AdGem postback: 未知のplayer_idを受信しました ({player_id})")
        return PlainTextResponse('unknown player', status_code=400)
    user_id = user_res[0]['id']

    # インストール系postback(nonpayable_install_goal=true)は報酬対象外なので、
    # 記録だけ行いポイントは付与しない(将来インストールpostbackを有効化した場合への保険)。
    is_nonpayable = params.get('nonpayable_install_goal') == 'true'
    points_awarded = 0 if is_nonpayable else max(0, round(amount * ADGEM_POINTS_MULTIPLIER))

    recorded = await _adgem_record_conversion_once(
        request_id, transaction_id, player_id, user_id, offer_id,
        amount, points_awarded, client_ip, str(request.url.query)
    )
    if not recorded:
        # 重複postback。AdGemには200を返して「受信済み・再送不要」であることを伝える。
        return PlainTextResponse('OK (duplicate)', status_code=200)

    if points_awarded > 0:
        # ポイントの加算処理そのものは広告機能から独立した points_service に委譲する。
        # idempotency_key を渡すことで、adgem_conversions側のrequest_id一意制約
        # (既存の重複postback対策)に加えて、point_history側でも二重付与を防ぐ。
        await points_service.add_points(
            user_id, points_awarded,
            reason='adgem_offer',
            description=f"広告オファー達成（offer_id: {offer_id}）" if offer_id else "広告オファー達成",
            source='ad',
            idempotency_key=f"adgem:{request_id}",
        )

    return PlainTextResponse('OK', status_code=200)


# =========================
# ポイント付与: ゲーム勝敗・スレへのレス
# =========================
# AdGemのpostbackと同様、実際の残高増減とidempotency制御はすべて
# points_service.add_points() に委譲する。ここではあくまで
# 「talk-ch独自の付与ルール(誰にいくつ渡すか)」を判断するだけで、
# users.pointsやpoint_historyには一切直接触れない。
THREAD_REPLY_POINTS = 1  # スレ主以外のレス1件につき、スレ主へ1ポイント


async def _award_thread_reply_points(thread_id: int, op_public_id: str, reply_id):
    """自分が立てたスレに自分以外のユーザーがレスした時、スレ主にポイントを付与する。

    スレッド作成には必ずログインが必要なため、op_public_idは常に
    users.public_idを指す。念のためusersテーブルに実在するか確認してから
    付与する(ログイン機能導入前の古いスレ等、IPベースのop_user_idが渡って
    きてしまった場合の保険)。
    idempotency_key に replies.id を使うことで、同じレスに対する処理が
    再実行されても二重付与されない。
    """
    try:
        user_res = await execute_query("SELECT id FROM users WHERE public_id = ?", [op_public_id])
        if not user_res:
            return
        op_id = user_res[0]['id']
        await points_service.add_points(
            op_id, THREAD_REPLY_POINTS,
            reason='thread_reply_bonus',
            description=f'自分のスレ(#{thread_id})へのレス',
            source='thread',
            idempotency_key=f'thread_reply:{reply_id}',
        )
    except Exception as e:
        print(f"スレレスポイント付与エラー(thread={thread_id}, reply={reply_id}): {e}")


def _token_hash(token: str) -> str:
    return hashlib.sha256((token or '').encode()).hexdigest()


def _make_token() -> str:
    return secrets.token_urlsafe(32)


async def _issue_token(user_id: int, purpose: str, expire_hours: int) -> str:
    token = _make_token()
    expires_at = (datetime.utcnow() + timedelta(hours=expire_hours)).isoformat()
    # DBには平文でなくハッシュを保存(DBが漏れてもリセットリンクとして使えない)。メールには生のトークンを送る。
    await execute_query(
        "INSERT INTO email_tokens (user_id, token, purpose, expires_at, used) VALUES (?, ?, ?, ?, 0)",
        [user_id, _token_hash(token), purpose, expires_at]
    )
    return token


async def _consume_token(token: str, purpose: str):
    
    res = await execute_query(
        "SELECT * FROM email_tokens WHERE token = ? AND purpose = ? AND used = 0",
        [_token_hash(token), purpose]
    )
    if not res:
        return None
    row = res[0]
    try:
        expires_at = datetime.fromisoformat(row['expires_at'])
    except Exception:
        return None
    if datetime.utcnow() > expires_at:
        return None
    await execute_query("UPDATE email_tokens SET used = 1 WHERE id = ?", [row['id']])
    user_res = await execute_query("SELECT * FROM users WHERE id = ?", [row['user_id']])
    return user_res[0] if user_res else None



_PW_SEM = asyncio.Semaphore(2)   # scrypt(約32MB/100ms CPU)の同時実行を制限


async def pw_check(hashed: str, password: str) -> bool:
    async with _PW_SEM:
        return await run_in_threadpool(check_password_hash, hashed, password)


async def pw_hash(password: str) -> str:
    async with _PW_SEM:
        return await run_in_threadpool(generate_password_hash, password)


_DUMMY_PW_HASH = generate_password_hash('dummy-password-for-timing')
_LOGIN_FAILS = {}            # key -> deque[失敗時刻]
LOGIN_FAIL_LIMIT, LOGIN_FAIL_WINDOW, LOGIN_IP_FAIL_LIMIT = 5, 600.0, 30


def _login_keys(username: str, ip):
    ipk = security_guard.ip_key(ip) if ip else 'unknown'
    return ('u', username.lower()[:40], ipk), ('i', ipk)


def _login_locked(username: str, ip) -> int:
    """ロック中なら残り秒数、そうでなければ0。(ユーザー名+IP)で5回、IP全体で30回失敗すると10分。"""
    now = time.monotonic()
    k_user, k_ip = _login_keys(username, ip)
    for k, limit in ((k_user, LOGIN_FAIL_LIMIT), (k_ip, LOGIN_IP_FAIL_LIMIT)):
        dq = _LOGIN_FAILS.get(k)
        if not dq:
            continue
        while dq and now - dq[0] > LOGIN_FAIL_WINDOW:
            dq.popleft()
        if len(dq) >= limit:
            return int(LOGIN_FAIL_WINDOW - (now - dq[0])) + 1
    return 0


def _login_failed(username: str, ip):
    now = time.monotonic()
    for k in _login_keys(username, ip):
        _LOGIN_FAILS.setdefault(k, deque()).append(now)
    if len(_LOGIN_FAILS) > 20000:
        for k in [k for k, dq in _LOGIN_FAILS.items() if not dq or now - dq[-1] > LOGIN_FAIL_WINDOW]:
            _LOGIN_FAILS.pop(k, None)


async def _authenticate_user(username: str, password: str):

    try:
        res = await execute_query("SELECT * FROM users WHERE username = ?", [username])
    except Exception as e:
        print(f"ログインエラー: {e}")
        res = []
    user = res[0] if res else None
    if not user:
        await pw_check(_DUMMY_PW_HASH, password)   # ユーザーが存在しなくても同じ時間をかける(存在確認の防止)
        return None
    if not await pw_check(user['password_hash'], password):
        return None
    return user


def _apply_login_session(request: Request, user: dict):
    role = user.get('role') or 'user'

    # 前に同じブラウザでログインしていた人の staff_* 等を引き継がない(権限の持ち越し・セッション固定化対策)
    request.session.clear()
    request.session['member_id'] = user['id']
    request.session['member_username'] = user['username']
    # 別アカウントへの切り替え時に古いキャッシュを引き継がないようにクリアしておく
    request.session.pop('member_public_id', None)
    request.session.pop('member_icon_path', None)

    if role != 'user':
        request.session['staff_id'] = user['id']
        request.session['staff_role'] = role
        request.session['staff_name'] = user['username']


@app.get('/login_secret_8823')
async def staff_login_form():
   
    return RedirectResponse(url='/login')


@app.post('/login_secret_8823')
async def staff_login(request: Request):
    return await member_login_submit(request)


@app.get('/staff_logout')
async def staff_logout(request: Request):
    request.session.clear()
    return RedirectResponse(url='/')


@app.get('/register')
async def register_form(request: Request):
    if is_member_logged_in(request):
        return RedirectResponse(url='/')
    resp = templates.TemplateResponse(request, 'register.html', _register_ctx(None))
    resp.headers['Cache-Control'] = 'no-store'    # フォームトークンが入るので、CDNやブラウザに使い回させない
    return resp


def _register_ctx(error):
    return {
        'error': error,
        'form_token': flood_guard.issue_form_token(),
        # Turnstileは、サイトキーと秘密鍵が両方設定されているときだけ表示・検証する
        'turnstile_sitekey': flood_guard.TURNSTILE_SITEKEY if (flood_guard.TURNSTILE_SECRET and flood_guard.TURNSTILE_SITEKEY) else '',
    }


@app.post('/register')
async def register_submit(request: Request):
    form = await request.form()
    username = (form.get('username') or '').strip()
    password = form.get('password') or ''
    password_confirm = form.get('password_confirm') or ''
    email = (form.get('email') or '').strip()

    def render_error(msg, status=400):
        return templates.TemplateResponse(request, 'register.html', _register_ctx(msg), status_code=status)

    # BANされた端末・回線からの再登録(BAN逃れ)を防ぐ
    if await is_banned_request(request, get_client_ip(request)):
        return render_error('現在この環境からは登録できません。')

    if not USERNAME_RE.match(username):
        return render_error('ユーザー名は半角英数字・アンダースコア・日本語(ひらがな/カタカナ/漢字)で2〜20文字にしてください。')
    if len(password) < 8:
        return render_error('パスワードは8文字以上にしてください。')
    if password != password_confirm:
        return render_error('パスワードが一致しません。')
    if email and not EMAIL_RE.match(email):
        return render_error('メールアドレスの形式が正しくありません。')

    # ボット対策: ハニーポット・フォームトークン・入力速度・Turnstile → 端末/IPごとの登録数の上限
    client_ip = get_client_ip(request)
    reg = await flood_guard.check_register(
        client_ip, form.get('ft'), form.get('website'), form.get('cf-turnstile-response'))
    if reg.action != 'ok':
        return render_error(reg.message or '登録できませんでした。')
    if await _register_rate_exceeded(request, client_ip):
        return render_error('登録が混み合っています。しばらくしてからお試しください。', 429)

    try:
        existing = await execute_query("SELECT id FROM users WHERE username = ?", [username])
        if existing:
            return render_error('そのユーザー名はすでに使われています。')
        if email:
            existing_email = await execute_query("SELECT id FROM users WHERE email = ?", [email])
            if existing_email:
                return render_error('そのメールアドレスはすでに登録されています。')

        password_hash = await pw_hash(password)
        public_id = await _generate_public_id()
        await execute_query(
            "INSERT INTO users (username, password_hash, email, email_verified, public_id, role, reg_ip, reg_token, reg_dev) "
            "VALUES (?, ?, ?, 0, ?, 'user', ?, ?, ?)",
            [username, password_hash, email or None, public_id,
             ban_ip_key(client_ip) if client_ip else None,
             request.cookies.get('user_bbs_token'), request.cookies.get(BAN_DEV_COOKIE)]
        )
        new_user_res = await execute_query("SELECT * FROM users WHERE username = ?", [username])
        if not new_user_res:
            return render_error('登録に失敗しました。もう一度お試しください。')
        new_user = new_user_res[0]
    except Exception as e:
        print(f"会員登録エラー: {e}")
        return render_error('データベースエラーが発生しました。')

    if email:
        token = await _issue_token(new_user['id'], 'verify', TOKEN_EXPIRE_HOURS_VERIFY)
        verify_url = f"{SITE_BASE_URL.rstrip('/')}/verify_email/{token}"
        await send_email(
            email,
            "【掲示板】メールアドレスの確認",
            f'<p>{html.escape(username)} 様</p>'
            f'<p>ご登録ありがとうございます。以下のリンクからメールアドレスを確認してください(24時間有効)。</p>'
            f'<p><a href="{verify_url}">{verify_url}</a></p>'
        )

    request.session.clear()   # 同じブラウザに残った前の人の staff_* を引き継がない
    request.session['member_id'] = new_user['id']
    request.session['member_username'] = new_user['username']
    request.session['member_public_id'] = public_id
    return RedirectResponse(url='/', status_code=303)


@app.get('/login')
async def member_login_form(request: Request):
    if is_member_logged_in(request):
        return RedirectResponse(url='/')
    return templates.TemplateResponse(request, 'login.html', {'error': None})


@app.post('/login')
async def member_login_submit(request: Request):
    form = await request.form()
    username = (form.get('username') or '').strip()
    password = form.get('password') or ''

    if await is_banned_request(request, get_client_ip(request)):
        return templates.TemplateResponse(
            request, 'login.html', {'error': 'この環境からはログインできません。'}, status_code=403
        )

    _ip = get_client_ip(request)
    _locked = _login_locked(username, _ip)
    if _locked:
        return templates.TemplateResponse(
            request, 'login.html',
            {'error': f'ログインの失敗が続いたため、{_locked // 60 + 1}分ほど待ってからお試しください。'}, status_code=429
        )
    user = await _authenticate_user(username, password)
    if not user:
        _login_failed(username, _ip)
        return templates.TemplateResponse(
            request, 'login.html', {'error': 'ユーザー名またはパスワードが違います。'}, status_code=401
        )
    _LOGIN_FAILS.pop(_login_keys(username, _ip)[0], None)
    _apply_login_session(request, user)
    return RedirectResponse(url='/', status_code=303)


@app.get('/logout')
async def member_logout(request: Request):
    request.session.clear()   # staff_id / staff_role / staff_name も確実に消す
    return RedirectResponse(url='/')


@app.get('/verify_email/{token}')
async def verify_email(request: Request, token: str):
    user = await _consume_token(token, 'verify')
    if not user:
        return error_page("確認リンクが無効か、有効期限が切れています。", 400)
    try:
        await execute_query("UPDATE users SET email_verified = 1 WHERE id = ?", [user['id']])
    except Exception as e:
        print(f"メール確認エラー: {e}")
        return error_page("データベースエラーが発生しました。", 500)
    return templates.TemplateResponse(request, 'email_verified.html', {})


@app.get('/forgot_password')
async def forgot_password_form(request: Request):
    return templates.TemplateResponse(request, 'forgot_password.html', {'sent': False})


@app.post('/forgot_password')
async def forgot_password_submit(request: Request):
    form = await request.form()
    email = (form.get('email') or '').strip()
    
    if email:
        try:
            res = await execute_query("SELECT * FROM users WHERE email = ?", [email])
        except Exception as e:
            print(f"パスワードリセット検索エラー: {e}")
            res = []
        if res:
            user = res[0]
            token = await _issue_token(user['id'], 'reset', TOKEN_EXPIRE_HOURS_RESET)
            reset_url = f"{SITE_BASE_URL.rstrip('/')}/reset_password/{token}"
            await send_email(
                email,
                "【掲示板】パスワード再設定",
                f'<p>{html.escape(user["username"])} 様</p>'
                f'<p>以下のリンクからパスワードを再設定してください(1時間有効)。</p>'
                f'<p><a href="{reset_url}">{reset_url}</a></p>'
                f'<p>心当たりがない場合は、このメールは無視してください。</p>'
            )

    return templates.TemplateResponse(request, 'forgot_password.html', {'sent': True})


@app.get('/reset_password/{token}')
async def reset_password_form(request: Request, token: str):
    return templates.TemplateResponse(request, 'reset_password.html', {'token': token, 'error': None})


@app.post('/reset_password/{token}')
async def reset_password_submit(request: Request, token: str):
    form = await request.form()
    password = form.get('password') or ''
    password_confirm = form.get('password_confirm') or ''

    if len(password) < 8:
        return templates.TemplateResponse(
            request, 'reset_password.html',
            {'token': token, 'error': 'パスワードは8文字以上にしてください。'}, status_code=400
        )
    if password != password_confirm:
        return templates.TemplateResponse(
            request, 'reset_password.html',
            {'token': token, 'error': 'パスワードが一致しません。'}, status_code=400
        )

    user = await _consume_token(token, 'reset')
    if not user:
        return templates.TemplateResponse(
            request, 'reset_password.html',
            {'token': token, 'error': 'リンクが無効か、有効期限が切れています。もう一度パスワード再設定をお試しください。'},
            status_code=400
        )

    try:
        await execute_query("UPDATE users SET password_hash = ? WHERE id = ?", [await pw_hash(password), user['id']])
    except Exception as e:
        print(f"パスワード更新エラー: {e}")
        return templates.TemplateResponse(
            request, 'reset_password.html',
            {'token': token, 'error': 'データベースエラーが発生しました。'}, status_code=500
        )

    return RedirectResponse(url='/login', status_code=303)


NG_WORDS = {
    'ﾀﾋ': 'タヒ',
    '死': 'タヒ',
    '死​ね': '〇ね',
    '死ね': '〇ね',
    'エロ': 'エ〇',
    'まんこ': 'ま〇こ',
    'ちんこ': 'ち〇こ',
    'マンコ': 'マ〇こ',
    'チンコ': 'チ〇こ',
    'セックス': 'セ。〇ス',
    'せっくす': 'せ。〇す',
    'おっぱい': 'お。〇い',
    'オッパイ': 'オ。〇イ',
    'レイプ': 'レ〇プ',
    'れいぷ': 'れ〇ぷ',
    'バカ': 'バ*',
    'アホ': 'ア*',
    'シコシコ': '4545',
    'オナニー': '0721',
    '射精': '身寸米青',
    '精子': '米青子',
}


def filter_ng_words(text):
    if not text:
        return text
    for ng_word, replaced_word in NG_WORDS.items():
        if ng_word in text:
            text = text.replace(ng_word, replaced_word)
    return text


# ---- サイトにいる人(オンライン人数・一覧) ----
# 「オンライン: ◯人」を押したときに「誰がいるか」を出すため、人数だけでなく在室者そのものを記録する。
# 「いる」とみなすのは次の2通りの合算(同じ人は1人):
#   ① どのページでも、最後にページを開いてから LOBBY_PRESENCE_TTL 秒以内の人(_SitePresenceMiddleware が記録。トップページは20秒ごとの更新も含む)
#   ② スレのWebSocketに接続中の人(接続が切れるまで。スレを開いたまま読んでいる人が2分で消えないように)
# スレの在室一覧(ConnectionManager.presence_snapshot)と同じ形式で返す。
# メモリ上に持つ(現在は単一workerなので問題なし。再起動すると空になるが、ページを開くたびに再登録される)。
LOBBY_PRESENCE_TTL = 120.0
LOBBY_PRESENCE_MAX = 5000
LOBBY_LIST_MAX = 100
_lobby_presence: dict = {}       # 在室キー -> (最後に見た時刻(monotonic), 在室情報)


async def _lobby_identity(request: Request) -> dict:
    """サイトにいる人の身元(API用)。会員は会員ID(複数タブ・複数端末でも1人)、ゲストは端末cookie単位で数える。
    表示するIDは掲示板の投稿と同じ「名無しさん + 日替わりID」。"""
    member = None
    try:
        member = await get_current_member(request)
    except Exception as e:
        print(f"ロビー在室: 会員情報の取得エラー: {e}")
    if member:
        return {'key': f"m:{member['id']}", 'guest': False,
                'username': member.get('username') or '(名前なし)', 'public_id': member.get('public_id') or ''}
    ip = get_client_ip(request)
    guest_id = get_daily_user_id(ip) if ip else secrets.token_hex(3)
    token = request.cookies.get('user_bbs_token') or request.cookies.get('game_player_token') or f"ip:{guest_id}"
    return {'key': f"g:{token}", 'guest': True, 'username': '名無しさん', 'guest_id': guest_id}


_SITE_PRESENCE_SKIP = ('/static/', '/api/', '/ws/', '/internal/', '/favicon', '/robots', '/sitemap', '/.well-known')


def _site_presence_touch_scope(scope):
    """ページ(HTML)を開いたリクエストから、在室者を記録する。DBには触れず、セッションとcookieだけで身元を決める。"""
    path = scope.get('path', '')
    if path.startswith(_SITE_PRESENCE_SKIP):
        return
    headers = {k: v for k, v in scope.get('headers', [])}
    if b'text/html' not in headers.get(b'accept', b''):      # 画像・JSなどの読み込みやfetchは数えない(ページを開いた人だけ)
        return
    session = scope.get('session') or {}
    member_id = session.get('member_id')
    if member_id:
        who = {'key': f"m:{member_id}", 'guest': False,
               'username': session.get('member_username') or '(名前なし)',
               'public_id': session.get('member_public_id') or ''}
    else:
        ip = _ip_from_scope(scope)
        guest_id = get_daily_user_id(ip) if ip else secrets.token_hex(3)
        cookies = headers.get(b'cookie', b'').decode('latin-1')
        token = None
        for part in cookies.split(';'):
            n, _, v = part.strip().partition('=')
            if n == 'user_bbs_token' and v:
                token = v
                break
        who = {'key': f"g:{token or 'ip:' + guest_id}", 'guest': True, 'username': '名無しさん', 'guest_id': guest_id}
    _lobby_presence_touch(who)


# ゲストは「2回目の記録」が来て初めて在室に数える。
# cookieを保存しないbot・巡回は1回見て去るため、アクセスのたびに新しい訪問者として
# 120秒間「ゲスト1人」になっていた(オンライン人数・ゲスト一覧の水増しの原因)。
# 初見のゲストはここ(保留)に置き、TTL内に同じキーがもう一度来たら在室へ昇格する。
# 実際の人はトップの20秒ごとの更新やスレを開く動作で自然に昇格する。
_lobby_pending: dict = {}        # 保留中のゲストキー -> 初回に見た時刻(monotonic)


def _lobby_presence_touch(who: dict):
    now = time.monotonic()
    if who.get('guest') and who['key'] not in _lobby_presence:
        first = _lobby_pending.get(who['key'])
        if first is None or now - first > LOBBY_PRESENCE_TTL:
            _lobby_pending[who['key']] = now
            if len(_lobby_pending) > LOBBY_PRESENCE_MAX or random.random() < 0.02:
                for k in [k for k, t in _lobby_pending.items() if now - t > LOBBY_PRESENCE_TTL]:
                    _lobby_pending.pop(k, None)
                while len(_lobby_pending) > LOBBY_PRESENCE_MAX:      # 異常に増えたら古い順に捨てる(メモリ保護)
                    _lobby_pending.pop(next(iter(_lobby_pending)), None)
            return
        _lobby_pending.pop(who['key'], None)                         # 2回目 → 在室に昇格
    old = _lobby_presence.get(who['key'])
    if old and not who.get('guest') and not who.get('public_id') and old[1].get('public_id'):
        who['public_id'] = old[1]['public_id']          # 既に分かっているプロフィールIDを、空の記録で消さない
    _lobby_presence[who['key']] = (now, who)
    if len(_lobby_presence) > LOBBY_PRESENCE_MAX or random.random() < 0.02:
        for k in [k for k, (t, _w) in _lobby_presence.items() if now - t > LOBBY_PRESENCE_TTL]:
            _lobby_presence.pop(k, None)
        while len(_lobby_presence) > LOBBY_PRESENCE_MAX:      # 異常に増えたら古い順に捨てる(メモリ保護)
            _lobby_presence.pop(next(iter(_lobby_presence)), None)


def _lobby_presence_snapshot(me_key: Optional[str] = None) -> dict:
    now = time.monotonic()
    merged: dict = {}
    for t, who in _lobby_presence.values():
        if now - t > LOBBY_PRESENCE_TTL:
            continue
        merged[who['key']] = who
    # スレのWebSocketに接続中の人も「サイトにいる人」に含める(同じ人は同じキーなので二重にならない)
    try:
        for room in manager.presence.values():
            for w in room.values():
                if not w:
                    continue
                if w.get('guest'):
                    key = f"g:{w.get('token') or 'ip:' + str(w.get('guest_id') or '')}"
                    merged.setdefault(key, {'key': key, 'guest': True, 'username': '名無しさん', 'guest_id': w.get('guest_id') or ''})
                else:
                    key = w['id']
                    cur = merged.get(key)
                    if cur is None or (not cur.get('public_id') and w.get('public_id')):
                        merged[key] = {'key': key, 'guest': False, 'username': w.get('username') or '(名前なし)',
                                       'public_id': w.get('public_id') or ''}
    except Exception as e:
        print(f"サイト在室: スレ接続の集計エラー: {e}")
    members, guests = [], []
    for who in merged.values():
        (guests if who['guest'] else members).append(who)
    members.sort(key=lambda m: (m.get('username') or '').lower())
    guests.sort(key=lambda g: g.get('guest_id') or '')
    return {
        'success': True,
        'count': len(members) + len(guests),
        'guests': len(guests),
        'members': [{'username': m['username'], 'public_id': m.get('public_id') or '', 'me': m['key'] == me_key}
                    for m in members[:LOBBY_LIST_MAX]],
        'guest_list': [{'name': g['username'], 'id': g.get('guest_id') or '', 'me': g['key'] == me_key}
                       for g in guests[:LOBBY_LIST_MAX]],
    }


ACTIVE_USERS_HAS_IP = False   # _ensure_ban_schema が起動時に設定する


async def update_and_get_user_counts(current_token, location, request=None):
    if location == "lobby" and request is not None:
        # 人数は在室者の記録から数える(誰がいるかの一覧と、人数が必ず一致する)。DBへの書き込み・集計も不要になる
        who = await _lobby_identity(request)
        _lobby_presence_touch(who)
        return _lobby_presence_snapshot()['count']
    now = datetime.utcnow()
    cutoff = (now - timedelta(minutes=2)).isoformat()

    if current_token:
        sql_upsert = """
        INSERT INTO active_users (token, location, last_seen) 
        VALUES (?, ?, ?) 
        ON CONFLICT(token) DO UPDATE SET location=excluded.location, last_seen=excluded.last_seen
        """
        upsert_params = [current_token, location, now.isoformat()]
        if ACTIVE_USERS_HAS_IP and request is not None:
            # 管理画面で「いまいる人の直近のIP」を見られるように記録する。
            # 在室の記録は2分で消える(下の掃除)ので、IPもその間しか残らない。
            sql_upsert = """
            INSERT INTO active_users (token, location, last_seen, ip) 
            VALUES (?, ?, ?, ?) 
            ON CONFLICT(token) DO UPDATE SET location=excluded.location, last_seen=excluded.last_seen, ip=excluded.ip
            """
            upsert_params.append(get_client_ip(request))
        # 自分の在室情報の書き込みはレスポンスをブロックしない。
        # D1へのHTTP往復が1回増えるだけでページ表示が体感で遅くなるため、
        # バックグラウンドで実行し、結果を待たずに人数取得へ進む
        # （カウントが自分の分だけ1人分ズレることがあるが表示上は無害）。
        asyncio.create_task(execute_query(sql_upsert, upsert_params))

    sql_count = "SELECT COUNT(*) as cnt FROM active_users WHERE location = ? AND last_seen >= ?"
    res = await execute_query(sql_count, [location, cutoff])
    count = res[0]['cnt'] if res and len(res) > 0 else 0

    if random.random() < 0.05:
        # 古いレコードの掃除も同様にバックグラウンドへ逃がす
        asyncio.create_task(execute_query("DELETE FROM active_users WHERE last_seen < ?", [cutoff]))

    return count


@app.get('/api/lobby/active_count')
async def api_lobby_active_count(request: Request):
    user_token = request.cookies.get('user_bbs_token')
    is_new_user = False
    if not user_token:
        user_token = str(uuid.uuid4())
        is_new_user = True
    count = await update_and_get_user_counts(user_token, "lobby", request)
    resp = json_resp({'success': True, 'active_count': count, 'count': count})
    if is_new_user:
        resp.set_cookie('user_bbs_token', user_token, max_age=60 * 60 * 24 * 365, httponly=True)
    return resp


@app.get('/api/lobby/online_users')
async def api_lobby_online_users(request: Request):
    """「オンライン: ◯人」を押したときの、いまサイトにいる人の一覧。会員は名前+プロフィールへのリンク、ゲストは名無しさん+日替わりID。"""
    who = await _lobby_identity(request)
    _lobby_presence_touch(who)          # 一覧を開いた本人も確実に含める
    resp = json_resp(_lobby_presence_snapshot(who['key']))
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.get('/privacy')
async def privacy(request: Request):
    return templates.TemplateResponse(request, 'privacy.html', {})


@app.get('/terms')
async def terms(request: Request):
    return templates.TemplateResponse(request, 'terms.html', {})


@app.get('/mascot_face_demo')
async def mascot_face_demo(request: Request):
    # マスコットの表情テスト用ページ(各表情をボタンで確認できる)
    return templates.TemplateResponse(request, 'mascot_face_demo.html', {})


@app.get('/roles')
async def roles(request: Request):
    return templates.TemplateResponse(request, 'roles.html', {})


@app.get('/rankings')
async def rankings(request: Request):
    async def top_n(game, n=30):
        # player_key が 'member:<users.id>' の行だけ users と結合し、
        # プロフィールリンク用のpublic_idとアイコンURLを一緒に取得する。
        # ゲストプレイヤーの行は public_id / icon_path が NULL になる。
        return await execute_query(
            "SELECT gr.display_name, gr.rating, gr.wins, gr.losses, gr.draws, "
            "       u.public_id AS public_id, u.icon_path AS icon_path "
            "FROM game_ratings gr "
            "LEFT JOIN users u ON gr.player_key = ('member:' || u.id) "
            "WHERE gr.game = ? ORDER BY gr.rating DESC LIMIT ?",
            [game, n]
        ) or []

    # テトリス・ブロック崩しは1人用のスコアランキング(game_ratings ではなく各ゲームのベストスコア表から取得)
    othello_ranking, chess_ranking, shogi_ranking, tetris_ranking, breakout_ranking = await asyncio.gather(
        top_n('othello'), top_n('chess'), top_n('shogi'),
        battle_games.tetris.top_scores(30), battle_games.breakout.top_scores(30)
    )
    return templates.TemplateResponse(request, 'rankings.html', {
        'othello_ranking': othello_ranking,
        'chess_ranking': chess_ranking,
        'shogi_ranking': shogi_ranking,
        'tetris_ranking': tetris_ranking,
        'breakout_ranking': breakout_ranking,
    })


@app.get('/profile/edit')
async def profile_edit_form(request: Request):
    if not is_member_logged_in(request):
        return RedirectResponse(url='/login')
    member_id = request.session.get('member_id')
    res = await execute_query("SELECT username, bio, icon_path FROM users WHERE id = ?", [member_id])
    user = res[0] if res else {'username': request.session.get('member_username'), 'bio': '', 'icon_path': None}

    avatar_error_map = {
        'type': '画像の形式が正しくないか、対応していないファイルです（PNG/JPEG/WEBP/GIF）。',
        'size': f'画像サイズは{MAX_AVATAR_SIZE_BYTES // (1024 * 1024)}MB以内にしてください。',
        'upload': 'アップロード中にエラーが発生しました。時間をおいて再度お試しください。',
        'empty': 'ファイルが選択されていません。',
    }
    avatar_error = avatar_error_map.get(request.query_params.get('avatar_error'))

    return templates.TemplateResponse(
        request, 'profile_edit.html', {'user': user, 'error': None, 'avatar_error': avatar_error}
    )


@app.post('/profile/avatar')
async def profile_avatar_upload(request: Request):
    if not is_member_logged_in(request):
        return RedirectResponse(url='/login')
    member_id = request.session.get('member_id')
    public_id = await get_member_public_id(request)

    form = await request.form()
    upload = form.get('avatar')

    if upload is None or not getattr(upload, 'filename', ''):
        return RedirectResponse(url=f'/profile/edit?avatar_error=empty', status_code=303)

    orig_filename = secure_filename(upload.filename)
    ext = os.path.splitext(orig_filename)[1].lower()

    # 拡張子/Content-Typeでの一次チェック（本格的な検証はPillowでのデコード時に行う）
    if ext not in ALLOWED_AVATAR_EXTENSIONS or upload.content_type not in ALLOWED_AVATAR_CONTENT_TYPES:
        return RedirectResponse(url=f'/profile/edit?avatar_error=type', status_code=303)

    contents = await upload.read()
    if len(contents) > MAX_AVATAR_SIZE_BYTES:
        return RedirectResponse(url=f'/profile/edit?avatar_error=size', status_code=303)

    try:
        webp_bytes = await security_guard.run_image_job(process_avatar_image, contents)
    except ValueError:
        return RedirectResponse(url=f'/profile/edit?avatar_error=type', status_code=303)
    except Image.DecompressionBombError:
        # 画素数が異常に大きい画像（解凍爆弾対策のPillow標準チェックに抵触）
        return RedirectResponse(url=f'/profile/edit?avatar_error=size', status_code=303)
    except Exception as e:
        print(f"アバター画像処理エラー: {e}")
        return RedirectResponse(url=f'/profile/edit?avatar_error=upload', status_code=303)

    try:
        unique_filename = f"avatars/{public_id or member_id}_{uuid.uuid4().hex}.webp"
        await run_in_threadpool(
            s3_client.put_object,
            Bucket=R2_BUCKET_NAME,
            Key=unique_filename,
            Body=webp_bytes,
            ContentType='image/webp',
            # ファイル名がuuidで一意なので、ブラウザ/CDNに長期キャッシュさせて再取得の負荷を減らす
            CacheControl='public, max-age=31536000, immutable',
        )
        icon_path = f"{R2_PUBLIC_URL.rstrip('/')}/{unique_filename}"
        await execute_query("UPDATE users SET icon_path = ? WHERE id = ?", [icon_path, member_id])
        request.session['member_icon_path'] = icon_path  # レス投稿時に使うキャッシュも更新
    except Exception as e:
        print(f"アバターアップロードエラー: {e}")
        return RedirectResponse(url=f'/profile/edit?avatar_error=upload', status_code=303)

    return RedirectResponse(url=f'/profile/{public_id}', status_code=303)


@app.post('/profile/edit')
async def profile_edit_submit(request: Request):
    if not is_member_logged_in(request):
        return RedirectResponse(url='/login')
    member_id = request.session.get('member_id')
    form = await request.form()
    username = (form.get('username') or '').strip()
    # bioは生のまま保存し、表示側(linkifyフィルター)でエスケープ＆リンク化する。
    # (以前はここでhtml.escapeしていたため、テンプレート側の自動エスケープと合わさって
    #  二重エスケープになっていた点を修正)
    bio = (form.get('bio') or '').strip()[:200]

    def render_error(msg):
        return templates.TemplateResponse(
            request, 'profile_edit.html',
            {'user': {'username': username, 'bio': bio}, 'error': msg}, status_code=400
        )

    if not USERNAME_RE.match(username):
        return render_error('ユーザー名は半角英数字・アンダースコア・日本語(ひらがな/カタカナ/漢字)で2〜20文字にしてください。')

    try:
        existing = await execute_query("SELECT id FROM users WHERE username = ? AND id != ?", [username, member_id])
        if existing:
            return render_error('そのユーザー名はすでに使われています。')
        await execute_query("UPDATE users SET username = ?, bio = ? WHERE id = ?", [username, bio, member_id])
    except Exception as e:
        print(f"プロフィール更新エラー: {e}")
        return render_error('データベースエラーが発生しました。')

    request.session['member_username'] = username
    public_id = await get_member_public_id(request)
    return RedirectResponse(url=f'/profile/{public_id}', status_code=303)



def _calc_win_rate(wins: int, losses: int, draws: int):
    """勝率を計算して表示用文字列を返す。対局数0の場合は '-' を返す。"""
    total = (wins or 0) + (losses or 0) + (draws or 0)
    if total == 0:
        return '-'
    rate = (wins or 0) / total * 100
    if rate == round(rate):
        return f"{rate:.0f}%"
    return f"{rate:.1f}%"


@app.get('/profile/{public_id}')
async def profile_view(request: Request, public_id: str):
    # ユーザー本体・作成スレ数・総レス数はpublic_id(URLの値)だけで引けるので、
    # 互いに依存する所がなく最初からまとめて並列に投げられる。
    # (旧実装は「ユーザー取得→ゲーム3種を1つずつ→スレ数→レス数→…」と
    #  10回前後のD1往復を全部直列にしていたため、プロフィールが特に重かった)
    res, thread_count_res, reply_count_res = await asyncio.gather(
        execute_query(
            "SELECT id, username, public_id, bio, icon_path, created_at, role FROM users WHERE public_id = ?",
            [public_id]
        ),
        execute_query("SELECT COUNT(*) as cnt FROM threads WHERE user_id = ?", [public_id]),
        # threads.user_id には会員のpublic_idが入るが、replies.user_id は運営投稿時に "STAFF"
        # が入る仕様のため、レス数は必ず poster_public_id 側で数える。
        execute_query("SELECT COUNT(*) as cnt FROM replies WHERE poster_public_id = ?", [public_id]),
    )
    if not res:
        return error_page("そのユーザーは見つかりませんでした。", 404)
    profile_user = res[0]
    board_stats = {
        'thread_count': thread_count_res[0]['cnt'] if thread_count_res else 0,
        'reply_count': reply_count_res[0]['cnt'] if reply_count_res else 0,
    }

    member_key = f"member:{profile_user['id']}"

    # ゲーム3種の成績・フォロー数・ログイン中会員情報・未読DM件数・ポイント残高も
    # 互いに独立なので並列化する。ポイント残高は points_service 経由で取得し、
    # users.points を直接SELECTしない(広告機能・ゲーム機能と同じ取得経路に揃える)。
    # 取得するのは「閲覧者本人」の残高。自分のページでは表示用、他人のページでは
    # ポイント送金フォームに「現在の保有ポイント」として出す(他人の残高は取得しない)。
    viewer_id = request.session.get('member_id')

    async def _viewer_balance():
        if not viewer_id:
            return None
        return await points_service.get_balance(viewer_id)

    othello_res, chess_res, shogi_res, follow_counts, current_member, unread_dm_count, points_balance, user_threads_res = await asyncio.gather(
        execute_query("SELECT rating, wins, losses, draws FROM game_ratings WHERE player_key = ? AND game = ?", [member_key, 'othello']),
        execute_query("SELECT rating, wins, losses, draws FROM game_ratings WHERE player_key = ? AND game = ?", [member_key, 'chess']),
        execute_query("SELECT rating, wins, losses, draws FROM game_ratings WHERE player_key = ? AND game = ?", [member_key, 'shogi']),
        get_follow_counts(profile_user['id']),
        get_current_member(request),
        get_unread_dm_count(request),
        _viewer_balance(),
        # このユーザーが立てたスレッド(新しい順・最大50件)。threads.user_id には会員のpublic_idが入る。
        execute_query(
            "SELECT id, title, category, created_at FROM threads WHERE user_id = ? ORDER BY id DESC LIMIT 50",
            [public_id]
        ),
    )
    user_threads = []
    for t in (user_threads_res or []):
        user_threads.append({
            'id': t['id'],
            'title': t.get('title') or '',
            'category_label': THREAD_CATEGORY_LABELS.get(t.get('category') or '', ''),
            'created_at': str(t.get('created_at') or '')[:10],
        })
    games = {}
    for g, gr in (('othello', othello_res), ('chess', chess_res), ('shogi', shogi_res)):
        if gr:
            row = gr[0]
            row['win_rate'] = _calc_win_rate(row.get('wins'), row.get('losses'), row.get('draws'))
            games[g] = row
        else:
            games[g] = None

    is_own_profile = bool(current_member) and str(current_member['id']) == str(profile_user['id'])

    # フォロー／ブロック／DMの状態（未ログイン・自分自身の場合はすべてFalse）
    follow_state = {'following': False, 'followed_by': False, 'mutual': False, 'blocked': False}
    if current_member and not is_own_profile:
        me = current_member['id']
        other = profile_user['id']
        following, followed_by, blocked_res = await asyncio.gather(
            is_following(me, other),
            is_following(other, me),
            execute_query(
                "SELECT 1 AS ok FROM blocks WHERE blocker_id = ? AND blocked_id = ? LIMIT 1",
                [me, other]
            ),
        )
        follow_state['following'] = following
        follow_state['followed_by'] = followed_by
        follow_state['mutual'] = following and followed_by
        follow_state['blocked'] = bool(blocked_res)

    return templates.TemplateResponse(request, 'profile.html', {
        'profile_user': profile_user,
        'role_badge': ROLE_BADGES.get(profile_user.get('role') or ''),
        'games': games,
        'board_stats': board_stats,
        'user_threads': user_threads,
        'is_own_profile': is_own_profile,
        'current_member': current_member,
        'follow_counts': follow_counts,
        'follow_state': follow_state,
        'report_reasons': REPORT_REASONS,
        'unread_dm_count': unread_dm_count,
        # ポイント残高は本人の個人ページにのみ表示する(他人の残高は非公開)。
        'points_balance': points_balance if is_own_profile else None,
        # 他人のページで送金フォームに出す、閲覧者自身の現在の保有ポイント。
        'my_points_balance': points_balance if (current_member and not is_own_profile) else None,
        'point_transfer_max': POINT_TRANSFER_MAX,
    })


@app.get('/archive')
async def archive_list(request: Request):
    try:
        page = int(request.query_params.get('page', 1))
    except (TypeError, ValueError):
        page = 1
    per_page = 20
    offset = (page - 1) * per_page
    rows = await execute_query(
        "SELECT * FROM archived_threads_index ORDER BY archived_at DESC LIMIT ? OFFSET ?",
        [per_page, offset]
    )
    archived_threads = rows or []
    has_next = len(archived_threads) == per_page
    total_pages = None
    try:
        cnt_rows = await execute_query("SELECT COUNT(*) AS cnt FROM archived_threads_index")
        total_count = int(cnt_rows[0]['cnt']) if cnt_rows else 0
        total_pages = max(1, -(-total_count // per_page))   # 切り上げ
        has_next = page < total_pages
    except Exception as e:
        print(f"過去ログ件数取得エラー: {e}")
    return templates.TemplateResponse(request, 'archive_list.html', {
        'archived_threads': archived_threads, 'current_page': page, 'has_next': has_next,
        'total_pages': total_pages,
        'page_numbers': _build_page_numbers(page, total_pages) if total_pages else [],
    })


@app.get('/archive/{thread_id}')
async def archive_view(request: Request, thread_id: int):
    archive_key = f"archive/thread_{thread_id}.json"
    try:
        def _fetch_archive():
            obj = s3_client.get_object(Bucket=R2_BUCKET_NAME, Key=archive_key)
            return obj['Body'].read()
        raw = await run_in_threadpool(_fetch_archive)
        payload = json.loads(raw.decode('utf-8'))
    except Exception as e:
        print(f"過去ログ取得エラー(thread_id={thread_id}): {e}")
        return error_page("この過去ログは見つかりませんでした", 404)

    thread = payload.get('thread', {})
    replies = payload.get('replies', [])

    for r in replies:
        if r.get('date'):
            try:
                dt_utc = datetime.fromisoformat(str(r['date']).replace('Z', '+00:00'))
                dt_jst = dt_utc + timedelta(hours=9)
                r['date'] = dt_jst.strftime('%Y-%m-%d %H:%M:%S')
            except Exception:
                pass
        if r.get('content'):
            # 以前は本文をエスケープせずに正規表現でリンク化していたため、過去ログに残った
            # <script> などがそのまま実行されうるXSSがあった。保存時に html.escape された
            # テキストが入っているので、いったん戻してから linkify(全文字をエスケープして
            # URLだけを<a>にする)で組み立て直す。タグは必ず無害化され、&gt;&gt;1 も正しく出る。
            r['content'] = linkify(html.unescape(str(r['content'])))

    return templates.TemplateResponse(request, 'archive_view.html', {
        'thread': thread, 'replies': replies, 'archived_at': payload.get('archived_at')
    })


ARCHIVE_SECRET = os.environ.get('ARCHIVE_SECRET')
ARCHIVE_PINNED_IDS = [1, 2, 3, 4]


def _archive_secret_ok(request) -> bool:
    got = request.headers.get('X-Archive-Secret') or ''
    return bool(ARCHIVE_SECRET) and hmac.compare_digest(got.encode(), ARCHIVE_SECRET.encode())


def _is_internal_ip(addr) -> bool:
    """内部・予約アドレス(SSRFの到達先になりうるもの)か。"""
    return (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved
            or addr.is_multicast or addr.is_unspecified)


def _safe_external_https_url(u: str) -> bool:
    """SSRF対策: https かつ、外部の公開ホストだけ許可する。

    以前は「ホスト名がIPアドレスの直書きでなければ許可」だったため、
    127.0.0.1 や 169.254.169.254(クラウドのメタデータ)へ解決されるドメイン
    (例: 127.0.0.1.nip.io)を渡すとそのまま内部へ到達できた。
    名前解決した結果のIPが内部・予約アドレスなら拒否する。
    (名前解決と接続の間でIPを差し替えるDNSリバインディングは、社内DNSの
     制御か、下の _SSRF_ALLOWED_HOSTS による明示許可で塞ぐ)"""
    from urllib.parse import urlparse
    import ipaddress as _ipa
    import socket as _socket
    try:
        p = urlparse(u or '')
        host = (p.hostname or '').lower().rstrip('.')
        if p.scheme != 'https' or not host:
            return False
        if p.username or p.password:            # user:pass@host 形式は使わない
            return False
        if host == 'localhost' or host.endswith('.localhost') or host.endswith('.local') or host.endswith('.internal'):
            return False
        # 移行先の標準ドメインだけを既定許可し、独自ドメインは環境変数で完全一致指定する。
        # 公開DNS名から内部IPへ解決する手法や、攻撃者管理ドメインへの任意アクセスを減らす。
        if host not in _SSRF_ALLOWED_HOSTS and not (host == 'supabase.co' or host.endswith('.supabase.co')):
            return False
        try:
            # IP literal は移行先として不要なので拒否(公開IP直指定も許可しない)。
            _ipa.ip_address(host)
            return False
        except ValueError:
            pass
        try:
            addrs = {info[4][0] for info in _socket.getaddrinfo(host, 443, type=_socket.SOCK_STREAM)}
        except Exception:
            return False                        # 解決できないホストは許可しない
        if not addrs:
            return False
        for a in addrs:
            if _is_internal_ip(_ipa.ip_address(a)):
                return False
        return True
    except Exception:
        return False


# SSRFチェックを通す必要がある相手(社内DNSやIP直指定が必要な既知のホスト)だけを明示的に並べる。
_SSRF_ALLOWED_HOSTS = {h.strip().lower() for h in os.environ.get('SSRF_ALLOWED_HOSTS', '').split(',') if h.strip()}


def _fetch_all_from_supabase(sb_url, sb_key, table, columns):
    """
    同期・ブロッキングなhttpx呼び出しを行う関数。
    このプロジェクトの他の同期I/O呼び出し(R2アクセス)と同様、
    必ず `await run_in_threadpool(_fetch_all_from_supabase, ...)` の形で呼ぶこと。
    直接awaitせずに呼ぶと、取得が終わるまでイベントループ全体がブロックされ、
    その間サイト全体が応答しなくなる(全ユーザーに影響する)。
    """
    all_rows = []
    page_size = 1000
    offset = 0
    headers = {
        "apikey": sb_key,
        "Authorization": f"Bearer {sb_key}",
    }
    while True:
        headers["Range"] = f"{offset}-{offset + page_size - 1}"
        resp = httpx.get(
            f"{sb_url.rstrip('/')}/rest/v1/{table}",
            params={"select": columns, "order": "id.asc"},
            headers=headers,
            timeout=30,
            follow_redirects=False,  # リダイレクトで内部宛先へ転送されるSSRFを防ぐ
        )
        if resp.status_code not in (200, 206):
            raise Exception(f"{table}取得エラー: {resp.status_code} {resp.text[:300]}")
        rows = resp.json()
        all_rows.extend(rows)
        if len(rows) < page_size:
            break
        offset += page_size
    return all_rows


async def _d1_batch_insert(table, columns, rows, chunk_size):
    """複数行をまとめたINSERT OR IGNOREをchunk_size件ずつDBに流し込む"""
    inserted = 0
    placeholders_one = "(" + ",".join(["?"] * len(columns)) + ")"
    for i in range(0, len(rows), chunk_size):
        chunk = rows[i:i + chunk_size]
        placeholders = ",".join([placeholders_one] * len(chunk))
        sql = f"INSERT OR IGNORE INTO {table} ({','.join(columns)}) VALUES {placeholders}"
        params = []
        for row in chunk:
            for col in columns:
                params.append(row.get(col))
        await execute_query(sql, params)
        inserted += len(chunk)
    return inserted


@app.post('/internal/migrate-from-supabase')
async def migrate_from_supabase(request: Request):
    if not _archive_secret_ok(request):
        return json_resp({"error": "unauthorized"}, 403)

    sb_url = request.headers.get('X-Supabase-Url')
    sb_key = request.headers.get('X-Supabase-Key')
    if not sb_url or not sb_key:
        return json_resp({"error": "X-Supabase-Url / X-Supabase-Key ヘッダーが必要です"}, 400)
    if not _safe_external_https_url(sb_url):
        return json_resp({"error": "X-Supabase-Url は https の外部ホストだけ指定できます"}, 400)

    try:
        threads = await run_in_threadpool(
            _fetch_all_from_supabase, sb_url, sb_key, 'threads', 'id,title,created_at,ip_address'
        )
        replies = await run_in_threadpool(
            _fetch_all_from_supabase, sb_url, sb_key, 'replies',
            'id,thread_id,author,content,user_id,is_admin,image_url,ip_address,date,role'
        )
    except Exception as e:
        return json_resp({"error": f"Supabaseからの取得に失敗しました: {e}"}, 500)

    try:
        threads_inserted = await _d1_batch_insert(
            'threads', ['id', 'title', 'created_at', 'ip_address'], threads, chunk_size=200
        )
        replies_inserted = await _d1_batch_insert(
            'replies', ['id', 'thread_id', 'author', 'content', 'user_id', 'is_admin', 'image_url', 'ip_address', 'date', 'role'], replies, chunk_size=90
        )
    except Exception as e:
        return json_resp({"error": f"DBへの書き込みに失敗しました: {e}"}, 500)

    return {
        "threads_fetched": len(threads),
        "replies_fetched": len(replies),
        "threads_inserted_or_ignored": threads_inserted,
        "replies_inserted_or_ignored": replies_inserted
    }


@app.post('/internal/migrate-from-supabase-safe')
async def migrate_from_supabase_safe(request: Request):
    # ID衝突を避けるため、今のDBの最大IDより確実に大きい番号にずらしてから追加する版
    if not _archive_secret_ok(request):
        return json_resp({"error": "unauthorized"}, 403)

    sb_url = request.headers.get('X-Supabase-Url')
    sb_key = request.headers.get('X-Supabase-Key')
    if not sb_url or not sb_key:
        return json_resp({"error": "X-Supabase-Url / X-Supabase-Key ヘッダーが必要です"}, 400)
    if not _safe_external_https_url(sb_url):
        return json_resp({"error": "X-Supabase-Url は https の外部ホストだけ指定できます"}, 400)

    try:
        max_tid_res = await execute_query("SELECT MAX(id) as m FROM threads", [])
        max_rid_res = await execute_query("SELECT MAX(id) as m FROM replies", [])
        current_max_tid = (max_tid_res[0]['m'] if max_tid_res and max_tid_res[0]['m'] is not None else 0)
        current_max_rid = (max_rid_res[0]['m'] if max_rid_res and max_rid_res[0]['m'] is not None else 0)
    except Exception as e:
        return json_resp({"error": f"現在のDBの最大IDの取得に失敗しました: {e}"}, 500)

    thread_offset = current_max_tid + 10000
    reply_offset = current_max_rid + 10000

    try:
        threads = await run_in_threadpool(
            _fetch_all_from_supabase, sb_url, sb_key, 'threads', 'id,title,created_at,ip_address'
        )
        replies = await run_in_threadpool(
            _fetch_all_from_supabase, sb_url, sb_key, 'replies',
            'id,thread_id,author,content,user_id,is_admin,image_url,ip_address,date,role'
        )
    except Exception as e:
        return json_resp({"error": f"Supabaseからの取得に失敗しました: {e}"}, 500)

    # ID・thread_idをまとめてずらす
    for t in threads:
        t['id'] = t['id'] + thread_offset
    for r in replies:
        r['id'] = r['id'] + reply_offset
        r['thread_id'] = r['thread_id'] + thread_offset

    try:
        threads_inserted = await _d1_batch_insert(
            'threads', ['id', 'title', 'created_at', 'ip_address'], threads, chunk_size=200
        )
        replies_inserted = await _d1_batch_insert(
            'replies', ['id', 'thread_id', 'author', 'content', 'user_id', 'is_admin', 'image_url', 'ip_address', 'date', 'role'], replies, chunk_size=90
        )
    except Exception as e:
        return json_resp({"error": f"DBへの書き込みに失敗しました: {e}"}, 500)

    return {
        "thread_offset": thread_offset,
        "reply_offset": reply_offset,
        "threads_fetched": len(threads),
        "replies_fetched": len(replies),
        "threads_inserted_or_ignored": threads_inserted,
        "replies_inserted_or_ignored": replies_inserted
    }


@app.post('/internal/rebuild-archive-index')
async def rebuild_archive_index(request: Request):
    # R2に実在するJSONから、D1の索引テーブル(archived_threads_index)を作り直す
    if not _archive_secret_ok(request):
        return json_resp({"error": "unauthorized"}, 403)

    rebuilt = []
    errors = []

    def _list_archive_keys():
        paginator = s3_client.get_paginator('list_objects_v2')
        keys = []
        for page in paginator.paginate(Bucket=R2_BUCKET_NAME, Prefix='archive/'):
            for obj in page.get('Contents', []):
                if obj['Key'].endswith('.json'):
                    keys.append(obj['Key'])
        return keys

    try:
        keys = await run_in_threadpool(_list_archive_keys)
    except Exception as e:
        return json_resp({"error": f"R2一覧の取得に失敗しました: {e}"}, 500)

    def _fetch_archive_json(key):
        obj = s3_client.get_object(Bucket=R2_BUCKET_NAME, Key=key)
        return obj['Body'].read()

    for key in keys:
        try:
            m = re.search(r'thread_(\d+)\.json$', key)
            if not m:
                continue
            tid = int(m.group(1))

            raw = await run_in_threadpool(_fetch_archive_json, key)
            payload = json.loads(raw.decode('utf-8'))

            title = payload.get('thread', {}).get('title', '(無題)')
            reply_count = len(payload.get('replies', []))
            archived_at = payload.get('archived_at') or datetime.utcnow().isoformat()

            await execute_query(
                "INSERT OR REPLACE INTO archived_threads_index (thread_id, title, reply_count, archived_at) VALUES (?, ?, ?, ?)",
                [tid, title, reply_count, archived_at]
            )
            rebuilt.append(tid)
        except Exception as e:
            errors.append({"key": key, "error": str(e)})
            print(f"索引再構築エラー({key}): {e}")

    return {"rebuilt_count": len(rebuilt), "rebuilt_thread_ids": rebuilt, "errors": errors}


@app.post('/internal/archive-old-threads')
async def archive_old_threads(request: Request):
    if not _archive_secret_ok(request):
        return json_resp({"error": "unauthorized"}, 403)

    days = int(os.environ.get('ARCHIVE_AFTER_DAYS', '30') or 30)
    cutoff = (datetime.utcnow() - timedelta(days=days)).isoformat()
    archived = []
    errors = []

    try:
        all_threads = await execute_query("SELECT * FROM threads", []) or []
    except Exception as e:
        return json_resp({"error": f"スレッド一覧の取得に失敗しました: {e}"}, 500)

    for t in all_threads:
        tid = int(t['id'])
        if tid in ARCHIVE_PINNED_IDS:
            continue

        try:
            last_reply_res = await execute_query(
                "SELECT date FROM replies WHERE thread_id = ? ORDER BY id DESC LIMIT 1",
                [tid]
            )
            last_activity = last_reply_res[0]['date'] if last_reply_res else t.get('created_at')
            if not last_activity or last_activity > cutoff:
                continue

            all_replies = await execute_query(
                "SELECT * FROM replies WHERE thread_id = ? ORDER BY id ASC",
                [tid]
            ) or []

            archive_payload = {
                "thread": t,
                "replies": all_replies,
                "archived_at": datetime.utcnow().isoformat()
            }

            archive_key = f"archive/thread_{tid}.json"
            await run_in_threadpool(
                s3_client.put_object,
                Bucket=R2_BUCKET_NAME,
                Key=archive_key,
                Body=json.dumps(archive_payload, ensure_ascii=False, indent=2).encode('utf-8'),
                ContentType='application/json'
            )

            await execute_query("DELETE FROM replies WHERE thread_id = ?", [tid])
            await execute_query("DELETE FROM threads WHERE id = ?", [tid])

            await execute_query(
                "INSERT OR REPLACE INTO archived_threads_index (thread_id, title, reply_count, archived_at) VALUES (?, ?, ?, ?)",
                [tid, t.get('title', '(無題)'), len(all_replies), datetime.utcnow().isoformat()]
            )

            archived.append(tid)
        except Exception as e:
            errors.append({"thread_id": tid, "error": str(e)})
            print(f"アーカイブエラー(thread_id={tid}): {e}")

    return {
        "archived_count": len(archived),
        "archived_thread_ids": archived,
        "errors": errors
    }


# =========================
# 対戦ゲーム(オセロ・チェス・将棋・人狼)。カジノと同じ構造:
#   game_service.py = 共通部品とレジストリ / battle_games/ = ゲームごとのモジュール
#   新ゲームは battle_games/ にファイルを足し、__init__.py に import + register を足すだけ
# =========================
game_service.init(globals())
battle_games.register_all(game_service)
game_service.mount(app)


MAX_THREAD_TAGS = 5
MAX_TAG_LENGTH = 15


def _sanitize_tags(raw: str):
    """カンマ区切りのタグ入力を、重複除去・NGワードフィルタ・エスケープした上で
    最大5個・1個あたり15文字までに制限したリストにする。"""
    tags = []
    for t in (raw or '').split(','):
        t = t.strip()
        if not t:
            continue
        t = html.escape(filter_ng_words(t))[:MAX_TAG_LENGTH]
        if t and t not in tags:
            tags.append(t)
        if len(tags) >= MAX_THREAD_TAGS:
            break
    return tags


def _parse_tags(raw_json):
    """DBに保存されたJSON文字列のタグを、壊れていても落ちないようにリストへ戻す。"""
    if not raw_json:
        return []
    try:
        parsed = json.loads(raw_json)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def _build_page_numbers(current: int, total: int, window: int = 2) -> list:
    """ページ切り替えに並べる番号を作る。多いときは「1 … 4 5 [6] 7 8 … 20」のように省略する。
    返すのは整数(ページ番号)か、省略を表す文字列 '…' のリスト。"""
    if total <= 1:
        return [1]
    current = max(1, min(current, total))
    pages = {1, total}
    pages.update(range(max(1, current - window), min(total, current + window) + 1))
    result = []
    prev = 0
    for p in sorted(pages):
        if prev and p - prev > 1:
            result.append('…')
        result.append(p)
        prev = p
    return result


async def _fetch_threads_with_stats(where_sql, where_params, order_sql, limit=None, offset=None):
    """threads を、レス数・最終更新日時・現在の閲覧人数・スレ主の表示名/アイコンつきで取得する共通ヘルパー"""
    active_cutoff = (datetime.utcnow() - timedelta(minutes=5)).isoformat()

    sql = f"""
        SELECT
            t.*,
            (SELECT COALESCE(MAX(r.post_num), 0) FROM replies r WHERE r.thread_id = t.id) AS replies_count,
            COALESCE(
                (SELECT MAX(r2.date) FROM replies r2 WHERE r2.thread_id = t.id),
                t.created_at
            ) AS last_activity,
            (SELECT COUNT(*) FROM active_users au
                WHERE au.location = ('thread_' || t.id) AND au.last_seen >= ?) AS thread_active_count,
            u.username AS op_username,
            u.icon_path AS op_icon_path
        FROM threads t
        LEFT JOIN users u ON u.public_id = t.user_id
        {where_sql}
        ORDER BY {order_sql}
    """
    params = [active_cutoff] + list(where_params)

    if limit is not None and 'replies_count' not in order_sql:
        # 並び替えにレス数を使わないときは、まず「最終更新・閲覧人数」だけで表示する件数に絞り込み、
        # 重いレス数の集計(COUNT)は絞り込んだ後の20件ぶんだけにする。
        # (旧: 全スレッドのレス数を毎回数えてから並べ替えていた。結果の並び・中身は同じ)
        sql = f"""
            SELECT
                t.*,
                (SELECT COALESCE(MAX(r.post_num), 0) FROM replies r WHERE r.thread_id = t.id) AS replies_count,
                u.username AS op_username,
                u.icon_path AS op_icon_path
            FROM (
                SELECT
                    t.*,
                    COALESCE(
                        (SELECT MAX(r2.date) FROM replies r2 WHERE r2.thread_id = t.id),
                        t.created_at
                    ) AS last_activity,
                    (SELECT COUNT(*) FROM active_users au
                        WHERE au.location = ('thread_' || t.id) AND au.last_seen >= ?) AS thread_active_count
                FROM threads t
                {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
            ) t
            LEFT JOIN users u ON u.public_id = t.user_id
            ORDER BY {order_sql}
        """
        return await execute_query(sql, params + [limit, offset or 0])

    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params += [limit, offset or 0]

    return await execute_query(sql, params)


# ---------------------------------------------------------------------
# スレッドのお気に入り(⭐)
# ---------------------------------------------------------------------
FAVORITE_LIMIT_PER_USER = 200       # 1人が登録できる上限
FAVORITE_WIDGET_LIMIT = 30          # ロビーのウィジェットに出す最大件数


async def _ensure_favorites_schema():
    """スレッドのお気に入り用テーブルを起動時に用意する(冪等)。"""
    conn = await _get_db_conn()
    async with _db_lock:
        try:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS thread_favorites (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    thread_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    UNIQUE (user_id, thread_id)
                )
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_thread_favorites_user ON thread_favorites(user_id, id)"
            )
            # 「最後に開いた日時」(ロビーのウィジェットの並び順用)。既存テーブルには列を足す
            try:
                await conn.execute("ALTER TABLE thread_favorites ADD COLUMN last_opened_at TEXT")
            except Exception:
                pass   # 追加済みのときは失敗するので無視してよい
            await conn.commit()
        except Exception as e:
            print(f"お気に入りのスキーマ作成エラー: {e}")


async def _load_thread_favorites(member_id):
    """ロビー用。(お気に入り済みスレIDのリスト, ウィジェット表示用スレ情報のリスト) を返す。
    未ログインなら両方空。新しく登録した順。"""
    if not member_id:
        return [], []
    ids_res, widget_res = await asyncio.gather(
        execute_query(
            "SELECT thread_id FROM thread_favorites WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            [member_id, FAVORITE_LIMIT_PER_USER]
        ),
        execute_query(
            "SELECT t.id, t.title, t.category, "
            "       (SELECT COALESCE(MAX(r.post_num), 0) FROM replies r WHERE r.thread_id = t.id) AS replies_count "
            "FROM thread_favorites f JOIN threads t ON t.id = f.thread_id "
            "WHERE f.user_id = ? "
            "ORDER BY COALESCE(f.last_opened_at, f.created_at) DESC, f.id DESC LIMIT ?",
            [member_id, FAVORITE_WIDGET_LIMIT]
        ),
    )
    ids = [int(r['thread_id']) for r in (ids_res or [])]
    widget = list(widget_res or [])
    for t in widget:
        if not t.get('category'):
            t['category'] = DEFAULT_THREAD_CATEGORY
    return ids, widget


async def _touch_favorite_opened(member_id, thread_id):
    """お気に入り済みのスレを開いたとき、「最後に開いた日時」を更新する(失敗しても無視)。"""
    try:
        await execute_query(
            "UPDATE thread_favorites SET last_opened_at = datetime('now') "
            "WHERE user_id = ? AND thread_id = ?",
            [member_id, thread_id]
        )
    except Exception as e:
        print(f"お気に入り開封日時の更新エラー: {e}")


@app.post('/api/thread_favorite/{thread_id}')
async def api_thread_favorite_toggle(request: Request, thread_id: int):
    """お気に入りのON/OFFを切り替える(会員のみ)。"""
    member_id, err = await _require_member(request)
    if err:
        return err

    exists = await execute_query("SELECT 1 AS ok FROM threads WHERE id = ? LIMIT 1", [thread_id])
    if not exists:
        return json_resp({"success": False, "error": "スレッドが見つかりません。"}, 404)

    try:
        current = await execute_query(
            "SELECT id FROM thread_favorites WHERE user_id = ? AND thread_id = ? LIMIT 1",
            [member_id, thread_id]
        )
        if current:
            await execute_query(
                "DELETE FROM thread_favorites WHERE user_id = ? AND thread_id = ?",
                [member_id, thread_id]
            )
            favorited = False
        else:
            cnt = await execute_query(
                "SELECT COUNT(*) AS cnt FROM thread_favorites WHERE user_id = ?", [member_id]
            )
            if cnt and int(cnt[0]['cnt']) >= FAVORITE_LIMIT_PER_USER:
                return json_resp({
                    "success": False,
                    "error": f"お気に入りは{FAVORITE_LIMIT_PER_USER}件までです。いらないものを外してください。"
                }, 400)
            await execute_query(
                "INSERT OR IGNORE INTO thread_favorites (user_id, thread_id, last_opened_at) "
                "VALUES (?, ?, datetime('now'))",
                [member_id, thread_id]
            )
            favorited = True
    except Exception as e:
        print(f"お気に入り処理エラー: {e}")
        return json_resp({"success": False, "error": "処理に失敗しました。"}, 500)

    return json_resp({"success": True, "favorited": favorited, "thread_id": thread_id})


@app.api_route('/', methods=['GET', 'HEAD'])
async def index(request: Request):
    client_ip = get_client_ip(request)
    if await is_banned_request(request, client_ip):
        return error_page("あなたはアクセス禁止（BAN）されています。", 403)

    if request.method == 'HEAD':
        return Response(content='', status_code=200)

    try:
        page = int(request.query_params.get('page', 1))
    except (TypeError, ValueError):
        page = 1
    per_page = 20
    start_index = (page - 1) * per_page

    search_query = request.query_params.get('q', '').strip()

    category = request.query_params.get('category', '').strip()
    if category not in THREAD_CATEGORY_VALUES:
        category = ''

    tag = request.query_params.get('tag', '').strip()[:MAX_TAG_LENGTH]

    sort = request.query_params.get('sort', DEFAULT_THREAD_SORT).strip()
    if sort not in THREAD_SORT_SQL:
        sort = DEFAULT_THREAD_SORT
    order_sql = THREAD_SORT_SQL[sort]

    where_clauses = []
    where_params = []
    if search_query:
        where_clauses.append("t.title LIKE ?")
        where_params.append(f"%{search_query}%")
    if category:
        where_clauses.append("t.category = ?")
        where_params.append(category)
    if tag:
        # tagsはJSON配列文字列で保存しているので、部分一致で引っかける簡易的な絞り込み
        where_clauses.append("t.tags LIKE ?")
        where_params.append(f'%"{tag}"%')
    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    user_token = request.cookies.get('user_bbs_token')
    is_new_user = False
    if not user_token:
        user_token = str(uuid.uuid4())
        is_new_user = True

    # スレ一覧本体と、スレの中身に依存しない他の問い合わせ(管理者の一言・
    # 閲覧人数・ログイン中会員情報・未読DM件数)は互いに無関係なので、
    # 直列にawaitせず並列に投げてD1往復の回数分の待ち時間を潰す。
    # (トップページは最もアクセスされるページなので、ここの直列化が
    #  サイト全体の体感速度に一番効いていた)
    threads_result, admin_result, active_count_result, current_member_result, unread_dm_result, thread_total_result, favorites_result = await asyncio.gather(
        _fetch_threads_with_stats(where_sql, where_params, order_sql, limit=per_page, offset=start_index),
        execute_query("SELECT message FROM admin_messages WHERE id = ?", [1]),
        update_and_get_user_counts(user_token, "lobby", request),
        get_current_member(request),
        get_unread_dm_count(request),
        # ページ番号表示用の総スレッド数(一覧と同じ絞り込み条件)
        execute_query(f"SELECT COUNT(*) AS cnt FROM threads t {where_sql}", list(where_params)),
        # ⭐お気に入り(ロビーのウィジェットと、スレ一覧の星の状態に使う。未ログインなら空)
        _load_thread_favorites(request.session.get('member_id')),
        return_exceptions=True,
    )

    if isinstance(admin_result, Exception) or not admin_result:
        admin_message = "ここに管理者の一言が表示されます。" if not isinstance(admin_result, Exception) else "管理者の一言の取得に失敗しました。"
    else:
        admin_message = admin_result[0]['message']

    active_count = 0 if isinstance(active_count_result, Exception) else active_count_result
    current_member = None if isinstance(current_member_result, Exception) else current_member_result
    unread_dm_count = 0 if isinstance(unread_dm_result, Exception) else unread_dm_result
    if isinstance(favorites_result, Exception):
        print(f"お気に入り取得エラー: {favorites_result}")
        favorite_ids, favorite_threads = [], []
    else:
        favorite_ids, favorite_threads = favorites_result
    favorite_ids = set(favorite_ids)

    # サイドバー最下部から開く「自分のプロフィール」タブ（ページ遷移なしでメイン
    # コンテンツ内に表示する用）に必要な自己紹介・ポイント・投稿数。
    # ログイン中の場合のみ取得し、互いに独立なので並列化する。
    own_bio = None
    own_points_balance = None
    own_thread_count = 0
    own_reply_count = 0
    if current_member:
        own_bio_res, own_points_res, own_thread_count_res, own_reply_count_res = await asyncio.gather(
            execute_query("SELECT bio FROM users WHERE id = ?", [current_member['id']]),
            points_service.get_balance(current_member['id']),
            execute_query("SELECT COUNT(*) as cnt FROM threads WHERE user_id = ?", [current_member['public_id']]),
            execute_query("SELECT COUNT(*) as cnt FROM replies WHERE poster_public_id = ?", [current_member['public_id']]),
            return_exceptions=True,
        )
        own_bio = own_bio_res[0]['bio'] if (own_bio_res and not isinstance(own_bio_res, Exception)) else None
        own_points_balance = None if isinstance(own_points_res, Exception) else own_points_res
        own_thread_count = own_thread_count_res[0]['cnt'] if (own_thread_count_res and not isinstance(own_thread_count_res, Exception)) else 0
        own_reply_count = own_reply_count_res[0]['cnt'] if (own_reply_count_res and not isinstance(own_reply_count_res, Exception)) else 0

    total_pages = None  # 総ページ数(件数の取得に失敗したときは None のまま = 番号は出さない)
    if isinstance(threads_result, Exception):
        print(f"スレッド一覧取得エラー: {threads_result}")
        threads = []
        has_next = False
    else:
        try:
            threads = threads_result
            has_next = len(threads) == per_page
            if not isinstance(thread_total_result, Exception) and thread_total_result:
                total_pages = max(1, -(-int(thread_total_result[0]['cnt']) // per_page))
                has_next = page < total_pages

            pinned_ids = [4, 3, 2, 1]
            pinned_threads = []

            # 固定表示は「検索・カテゴリ絞り込み・並び替えなし」かつ1ページ目の時だけ行う
            show_pinned = (not search_query) and (not category) and (not tag) and sort == DEFAULT_THREAD_SORT and page == 1

            if show_pinned:
                for pid in pinned_ids:
                    for i, t in enumerate(threads):
                        if int(t['id']) == pid:
                            pinned_threads.append(threads.pop(i))
                            break

                # 固定スレは最大4件なので、1件ずつSELECTせずIN句で1往復にまとめる。
                # (旧実装は最大4回の追加ラウンドトリップを発生させていた)
                missing_ids = [
                    pid for pid in pinned_ids
                    if not any(int(pt['id']) == pid for pt in pinned_threads)
                ]
                if missing_ids:
                    try:
                        placeholders = ",".join("?" for _ in missing_ids)
                        pinned_res = await _fetch_threads_with_stats(
                            f"WHERE t.id IN ({placeholders})", missing_ids, order_sql
                        )
                        by_id = {int(r['id']): r for r in pinned_res}
                        for pid in missing_ids:
                            if pid in by_id:
                                pinned_threads.append(by_id[pid])
                    except Exception as pe:
                        print(f"固定スレッド取得エラー: {pe}")

                for pt in pinned_threads:
                    pt['is_pinned'] = True
                    threads.insert(0, pt)

            for t in threads:
                if t.get('is_pinned') or int(t['id']) in [1, 2, 3, 4]:
                    t['is_pinned'] = True
                if not t.get('category'):
                    t['category'] = DEFAULT_THREAD_CATEGORY
                t['tags_list'] = _parse_tags(t.get('tags'))
        except Exception as e:
            print(f"スレッド一覧取得エラー: {e}")
            threads = []
            has_next = False

    is_admin_user = can_manage_board(request)

    # 取引所で購入・適用した壁紙/フォントを自分の画面に反映する
    market_equipped = None
    if current_member:
        try:
            market_equipped = await market_service.get_equipped(current_member['id'])
        except Exception as ee:
            print(f"適用アイテム取得エラー(index): {ee}")

    response = templates.TemplateResponse(request, 'index.html', {
        'own_bio': own_bio,
        'own_points_balance': own_points_balance,
        'own_thread_count': own_thread_count,
        'own_reply_count': own_reply_count,
        'threads': threads,
        'admin_message': admin_message,
        'is_admin_user': is_admin_user,
        'current_member': current_member,
        'unread_dm_count': unread_dm_count,
        'active_count': active_count,
        'current_page': page,
        'has_next': has_next,
        'total_pages': total_pages,
        'page_numbers': _build_page_numbers(page, total_pages) if total_pages else [],
        'search_query': search_query,
        'thread_categories': THREAD_CATEGORIES,
        'thread_category_labels': THREAD_CATEGORY_LABELS,
        'thread_category_colors': THREAD_CATEGORY_COLORS,
        'current_category': category,
        'current_tag': tag,
        'thread_sort_options': THREAD_SORT_OPTIONS,
        'current_sort': sort,
        'current_year': datetime.utcnow().year,
        'category_meta_json': json.dumps(
            {key: {'label': label, 'color': color} for key, label, color in THREAD_CATEGORIES},
            ensure_ascii=False
        ),
        'current_member_json': json.dumps(current_member, ensure_ascii=False) if current_member else 'null',
        'market_equipped': market_equipped,
        'favorite_ids': favorite_ids,
        'favorite_threads': favorite_threads,
    })

    if is_new_user:
        response.set_cookie('user_bbs_token', user_token, max_age=60 * 60 * 24 * 365, httponly=True)

    return response


@app.post('/update_admin_message')
async def update_admin_message(request: Request):
    if not can_manage_board(request):
        return text_resp("権限がありません", 403)
    form = await request.form()
    message = form.get('message')
    if message:
        try:
            await execute_query("UPDATE admin_messages SET message = ? WHERE id = ?", [message, 1])
        except Exception as e:
            print(f"メッセージ更新エラー: {e}")
    return RedirectResponse(url='/', status_code=303)


@app.post('/create_thread')
async def create_thread(request: Request):
    client_ip = get_client_ip(request)
    if await is_banned_request(request, client_ip):
        return json_resp({"error": "あなたはアクセス禁止（BAN）されています。"}, 403)

    if not is_member_logged_in(request):
        return json_resp({"error": "スレッドを作成するにはログインが必要です。", "login_required": True}, 401)

    form = await request.form()
    title = form.get('title')
    if not title:
        return json_resp({"error": "タイトルが必要です"}, 400)

    title = filter_ng_words(title)
    title = html.escape(title)

    if len(title) > 30:
        return json_resp({"error": "スレッド名は30文字以内で入力してください"}, 400)

    category = form.get('category', DEFAULT_THREAD_CATEGORY)
    if category not in THREAD_CATEGORY_VALUES:
        category = DEFAULT_THREAD_CATEGORY

    tags = _sanitize_tags(form.get('tags', ''))
    tags_json = json.dumps(tags, ensure_ascii=False)

    is_admin = can_manage_board(request)
    now = time.time()

    # スレ作成はログイン必須なので、制限は「会員ごと」にかける(共有IP・Webプロキシ経由の会員を巻き込まない)。
    # proxy/VPNだから長くする、という扱いもやめた(会員ごとの制限で足りる)。
    thread_cooldown = 300
    thread_key = (await get_member_public_id(request)) or client_ip

    if not is_admin:
        if thread_key in LAST_THREAD_TIMES and now - LAST_THREAD_TIMES[thread_key] < thread_cooldown:
            remaining_time = int(thread_cooldown - (now - LAST_THREAD_TIMES[thread_key]))
            minutes = remaining_time // 60
            seconds = remaining_time % 60
            return json_resp({"error": f"スレッド作成は5分に1回までです。あと {minutes}分 {seconds}秒 お待ちください。"}, 429)

    LAST_THREAD_TIMES[thread_key] = now

    try:
        member_public_id = await get_member_public_id(request)
        await execute_query(
            "INSERT INTO threads (title, ip_address, category, user_id, tags) VALUES (?, ?, ?, ?, ?)",
            [title, client_ip, category, member_public_id, tags_json]
        )
        res = await execute_query("SELECT * FROM threads ORDER BY id DESC LIMIT 1")
        new_thread = res[0] if res else None
        if new_thread and not new_thread.get('category'):
            new_thread['category'] = category
        if new_thread:
            new_thread['tags_list'] = tags
    except Exception as e:
        print(f"スレッド作成エラー: {e}")
        return json_resp({"error": "データベースエラーが発生しました"}, 500)

    return {"success": True, "thread": new_thread}


# --- 「もっと見る」用: 過去のレスを追加読み込みするAPI ---
# =========================
# スレ内検索: 画面にまだ読み込んでいない過去レスも含めて、サーバー側で検索する。
#   ・本文と名前を部分一致で検索(新しいレスから順に SEARCH_LIMIT 件ずつ。続きは before_id で取得)
#   ・本文は html.escape 済みで保存されているので、検索語も同じ形にして比べる
#   ・連打で負荷をかけられないよう、同じ端末からは SEARCH_MIN_INTERVAL 秒に1回まで
#   ・サイレントBANで保存されなかった書き込みは、当然ここにも出ない
# =========================
SEARCH_LIMIT = 30
SEARCH_MAX_LEN = 100
SEARCH_MAX_TERMS = 6
SEARCH_TERM_LEN = 50
SEARCH_MIN_INTERVAL = 0.4
SEARCH_SCAN_WINDOW = 20000      # 1回のリクエストで調べるレス数の上限(20万レスなら10回に分けて調べる)
_SEARCH_LAST = {}

# レスをクライアントへ返すとき、絶対に渡さない列(IP・端末識別子など)。
_REPLY_PRIVATE_KEYS = ('ip_address', 'visitor_token', 'visitor_dev', 'device_hash', 'fp')


def _like_pat(s):
    """LIKE用のパターン。本文は html.escape 済みで保存されているので検索語も同じ形にする。
    % _ は文字そのものとして扱う(エスケープ文字は '!')。"""
    esc = html.escape(s).replace('!', '!!').replace('%', '!%').replace('_', '!_')
    return f'%{esc}%'


def _parse_search_terms(q):
    """検索語を分解する。空白区切り=AND、"..." はフレーズ、先頭が - なら除外語。"""
    include, exclude = [], []
    for m in re.finditer(r'(-?)"([^"]+)"|(-?)(\S+)', q or ''):
        neg = (m.group(1) or m.group(3)) == '-'
        word = (m.group(2) or m.group(4) or '').strip()[:SEARCH_TERM_LEN]
        if not word or word == '-':
            continue
        (exclude if neg else include).append(word)
    return include[:SEARCH_MAX_TERMS], exclude[:SEARCH_MAX_TERMS]


def _jst_day_to_utc(day_str, add_days=0):
    """'YYYY-MM-DD'(日本時間の日付) → その日の0時(JST)をUTCにした 'YYYY-MM-DD HH:MM:SS'。不正ならNone。"""
    try:
        d = datetime.strptime((day_str or '').strip(), '%Y-%m-%d') + timedelta(days=add_days)
        return (d - timedelta(hours=9)).strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return None


def _search_snippet(content, q, width=50):
    text = html.unescape(re.sub(r'<[^>]+>', ' ', str(content or '')))
    text = re.sub(r'\s+', ' ', text).strip()
    pos = text.lower().find(q.lower()) if q else -1
    if pos < 0:
        return text[:width * 2] + ('…' if len(text) > width * 2 else '')
    start, end = max(0, pos - width), min(len(text), pos + len(q) + width)
    return ('…' if start > 0 else '') + text[start:end] + ('…' if end < len(text) else '')


def _int_param(request, name):
    try:
        v = request.query_params.get(name)
        return int(v) if v not in (None, '') else None
    except (TypeError, ValueError):
        return None


@app.get('/thread/{thread_id}/search_replies')
async def search_replies(request: Request, thread_id: int):
    """スレ内検索(詳細検索対応)。
    q        : キーワード。空白区切り=AND / "フレーズ" / -除外語   (本文・名前にマッチ)
    author   : 名前(部分一致)
    uid      : 表示ID(ID:xxxx の xxxx。完全一致)
    date_from/date_to : 日本時間の日付 YYYY-MM-DD(両端含む)
    has_image: 1 なら画像付きのみ
    quoted   : N なら >>N を含むレスだけ
    order    : desc(新しい順・既定) / asc(古い順)
    before_num / after_num : 続きを調べるためのカーソル(レス番号)

    レス数が多いスレ(最大20万)でも、1回のリクエストで調べるのは SEARCH_SCAN_WINDOW 件まで。
    DBロックを長く握らず、続きは画面側が自動で順に頼む(進み具合は scanned / total で返す)。
    """
    client_ip = get_client_ip(request)
    if await is_banned_request(request, client_ip):
        return json_resp({"success": False, "error": "Banned"}, 403)

    q = (request.query_params.get('q') or '').strip()[:SEARCH_MAX_LEN]
    author = (request.query_params.get('author') or '').strip()[:SEARCH_TERM_LEN]
    uid = (request.query_params.get('uid') or '').strip()
    if uid.lower().startswith('id:'):
        uid = uid[3:].strip()
    uid = uid[:40]
    date_from = _jst_day_to_utc(request.query_params.get('date_from'))
    date_to_excl = _jst_day_to_utc(request.query_params.get('date_to'), add_days=1)
    has_image = request.query_params.get('has_image') in ('1', 'true', 'on')
    quoted = _int_param(request, 'quoted')
    if quoted is not None and not (1 <= quoted <= 1000000):
        quoted = None
    asc = request.query_params.get('order') == 'asc'
    before_num = _int_param(request, 'before_num')
    after_num = _int_param(request, 'after_num')

    inc, exc = _parse_search_terms(q)
    has_filter = bool(inc or exc or author or uid or date_from or date_to_excl or has_image or quoted)
    empty = {"success": True, "results": [], "terms": [], "has_more": False, "next_cursor": None,
             "scanned": 0, "total": 0}
    if not has_filter:
        return empty

    # 連打対策。共有IP(プロキシ・携帯回線)の人を巻き込まないよう、cookieがあればcookie単位で数える
    tok = request.cookies.get('user_bbs_token')
    rl_key = tok if _valid_token(tok) else client_ip
    now = time.time()
    if now - _SEARCH_LAST.get(rl_key, 0) < SEARCH_MIN_INTERVAL:
        return json_resp({"success": False, "error": "検索が速すぎます。少し待ってください。"}, 429)
    if len(_SEARCH_LAST) > 5000:
        _SEARCH_LAST.clear()
    _SEARCH_LAST[rl_key] = now

    try:
        tot = await execute_query("SELECT MAX(post_num) AS m FROM replies WHERE thread_id = ?", [thread_id])
    except Exception as e:
        print(f"スレ内検索エラー: {e}")
        return json_resp({"success": False, "error": "検索に失敗しました。"}, 500)
    total = int((tot[0]['m'] if tot else 0) or 0)
    if total <= 0:
        return empty

    # 今回調べるレス番号の範囲 [lo, hi]
    if asc:
        lo = (after_num or 0) + 1
        hi = min(total, lo + SEARCH_SCAN_WINDOW - 1)
        if lo > total:
            return {**empty, "terms": inc, "scanned": total, "total": total}
    else:
        hi = min(total, (before_num - 1) if before_num else total)
        lo = max(1, hi - SEARCH_SCAN_WINDOW + 1)
        if hi < 1:
            return {**empty, "terms": inc, "scanned": total, "total": total}

    where = ["r.thread_id = ?", "r.post_num BETWEEN ? AND ?", "r.content != ?"]
    params = [thread_id, lo, hi, _HOT_RETRACTED]
    for w in inc:   # 各語は本文か名前のどちらかに含まれていればよい(語同士はAND)
        where.append("(r.content LIKE ? ESCAPE '!' OR r.author LIKE ? ESCAPE '!')")
        p = _like_pat(w)
        params += [p, p]
    for w in exc:
        where.append("COALESCE(r.content, '') NOT LIKE ? ESCAPE '!'")
        params.append(_like_pat(w))
    if author:
        where.append("r.author LIKE ? ESCAPE '!'")
        params.append(_like_pat(author))
    if uid:
        where.append("r.user_id = ?")
        params.append(uid)
    if date_from:
        where.append("datetime(r.date) >= datetime(?)")
        params.append(date_from)
    if date_to_excl:
        where.append("datetime(r.date) < datetime(?)")
        params.append(date_to_excl)
    if has_image:
        where.append("(r.image_url IS NOT NULL AND r.image_url != '')")
    quote_re = None
    if quoted:
        where.append("r.content LIKE ?")
        params.append(f'%&gt;&gt;{quoted}%')          # >>5 が >>50 にも当たるので、あとで正規表現で絞る
        quote_re = re.compile(r'(?:&gt;&gt;|>>)' + str(quoted) + r'(?!\d)')

    sql = ("SELECT r.id, r.author, r.content, r.date, r.image_url, r.post_num "
           "FROM replies r WHERE " + " AND ".join(where) +
           f" ORDER BY r.post_num {'ASC' if asc else 'DESC'} LIMIT ?")
    params.append(SEARCH_LIMIT + 1)
    try:
        rows = await execute_query(sql, params) or []
    except Exception as e:
        print(f"スレ内検索エラー: {e}")
        return json_resp({"success": False, "error": "検索に失敗しました。"}, 500)

    if len(rows) > SEARCH_LIMIT:
        # 件数が上限に達した: 最後に返す件の次から続きを調べる
        rows = rows[:SEARCH_LIMIT]
        edge = rows[-1]['post_num']
        has_more, cursor = True, edge
    else:
        # この範囲は最後まで調べた
        edge = hi if asc else lo
        has_more = (hi < total) if asc else (lo > 1)
        cursor = edge if has_more else None
    scanned = edge if asc else (total - edge + 1)

    if quote_re:
        rows = [r for r in rows if quote_re.search(str(r.get('content') or ''))]
    first_term = inc[0] if inc else ''
    results = [{
        'id': r['id'],
        'post_num': r['post_num'],
        'author': html.unescape(r.get('author') or ''),
        'date': _to_jst_string(r.get('date')),
        'text': _search_snippet(r.get('content'), first_term),
        'has_image': bool(r.get('image_url')),
    } for r in rows]
    return {"success": True, "results": results, "terms": inc, "has_more": has_more,
            "next_cursor": cursor, "scanned": scanned, "total": total}


def _reply_row_to_client(r, post_num, op_user_id):
    """レス1行を、画面に渡す形(リンク化済み本文・JST日時・is_op付き)にする。内部用の列は落とす。"""
    d = dict(r)
    for k in _REPLY_PRIVATE_KEYS:
        d.pop(k, None)
    if d.get('date'):
        try:
            dt_utc = datetime.fromisoformat(str(d['date']).replace('Z', '+00:00'))
            d['date'] = (dt_utc + timedelta(hours=9)).strftime('%Y-%m-%d %H:%M:%S')
        except Exception:
            pass
    if d.get('content'):
        try:
            c = str(d['content'])
            c = re.sub(r'(https?://[^\s<>]+)', r'<a href="\1" target="_blank" style="color: #38bdf8; text-decoration: underline;">\1</a>', c)
            c = re.sub(r'&gt;&gt;(\d+)|>>(\d+)', r'<a href="#post-\1\2" class="post-anchor" onclick="scrollToPost(\1\2); return false;">&gt;&gt;\1\2</a>', c)
            d['content'] = c
        except Exception:
            pass
    d['is_op'] = bool(op_user_id) and d.get('user_id') == op_user_id
    d['post_num'] = post_num
    return d


# 「>>N」で引用されたのに画面へ読み込んでいないレスを、番号を指定してピンポイントで取る。
#   /thread/{id}/replies_by_num?nums=12,45,300   (1回に最大 BYNUM_MAX 件)
BYNUM_MAX = 20
BYNUM_MIN_INTERVAL = 0.15
_BYNUM_LAST = {}


@app.get('/thread/{thread_id}/replies_by_num')
async def replies_by_num(request: Request, thread_id: int):
    client_ip = get_client_ip(request)
    if await is_banned_request(request, client_ip):
        return json_resp({"success": False, "error": "Banned"}, 403)

    nums = []
    for part in (request.query_params.get('nums') or '').split(',')[:BYNUM_MAX * 2]:
        part = part.strip()
        if part.isdigit() and 1 <= int(part) <= 1000000 and int(part) not in nums:
            nums.append(int(part))
    nums = nums[:BYNUM_MAX]
    if not nums:
        return {"success": True, "replies": [], "missing": []}

    tok = request.cookies.get('user_bbs_token')
    rl_key = tok if _valid_token(tok) else client_ip
    now = time.time()
    if now - _BYNUM_LAST.get(rl_key, 0) < BYNUM_MIN_INTERVAL:
        return json_resp({"success": False, "error": "リクエストが速すぎます。"}, 429)
    if len(_BYNUM_LAST) > 5000:
        _BYNUM_LAST.clear()
    _BYNUM_LAST[rl_key] = now

    ph = ','.join('?' * len(nums))
    try:
        rows_res, thread_res = await asyncio.gather(
            execute_query(
                "SELECT r.*, u.icon_path AS icon_path FROM replies r "
                "LEFT JOIN users u ON u.public_id = r.poster_public_id "
                f"WHERE r.thread_id = ? AND r.post_num IN ({ph}) ORDER BY r.post_num",
                [thread_id] + nums),
            execute_query("SELECT ip_address, user_id FROM threads WHERE id = ?", [thread_id]),
        )
        rows = [dict(r) for r in (rows_res or [])]
        await _attach_reply_fonts(rows)
        op_user_id = resolve_op_user_id(thread_res[0]) if thread_res else None
        out = []
        for r in rows:
            out.append(_reply_row_to_client(r, r.get('post_num'), op_user_id))
        got = {r['post_num'] for r in out}
        return {"success": True, "replies": out, "missing": [n for n in nums if n not in got]}
    except Exception as e:
        print(f"番号指定レス取得エラー: {e}")
        return json_resp({"success": False, "error": "データベースエラー", "replies": [], "missing": []}, 500)


@app.get('/thread/{thread_id}/get_older_replies')
async def get_older_replies(request: Request, thread_id: int):
    client_ip = get_client_ip(request)
    if await is_banned_request(request, client_ip):
        return json_resp({"success": False, "error": "Banned"}, 403)

    before_id_raw = request.query_params.get('before_id')
    try:
        before_id = int(before_id_raw) if before_id_raw is not None else None
    except (TypeError, ValueError):
        before_id = None
    if not before_id:
        return json_resp({"success": False, "error": "before_idが必要です", "replies": [], "has_more": False}, 400)

    try:
        LOAD_LIMIT = 300
        # 件数カウント・過去レス本体・スレ情報(スレ主判定用)は互いに依存しないので並列に投げる
        older_res, thread_res = await asyncio.gather(
            execute_query(
                """SELECT r.*, u.icon_path AS icon_path
                   FROM replies r
                   LEFT JOIN users u ON u.public_id = r.poster_public_id
                   WHERE r.thread_id = ? AND r.id < ?
                   ORDER BY r.id DESC LIMIT ?""",
                [thread_id, before_id, LOAD_LIMIT]
            ),
            execute_query("SELECT ip_address, user_id FROM threads WHERE id = ?", [thread_id]),
        )
        older_replies = list(reversed(older_res)) if older_res else []
        await _attach_reply_fonts(older_replies)
        if all(r.get('post_num') is not None for r in older_replies):
            start_num = None          # 保存済みの番号をそのまま使う(数え直さない)
            count_before = (older_replies[0]['post_num'] - 1 + len(older_replies)) if older_replies else 0
        else:                         # 未採番の行が残っているときだけ、従来どおり数える
            cres = await execute_query("SELECT COUNT(*) as cnt FROM replies WHERE thread_id = ? AND id < ?", [thread_id, before_id])
            count_before = cres[0]['cnt'] if cres else 0
            start_num = count_before - len(older_replies) + 1
        op_user_id = resolve_op_user_id(thread_res[0]) if thread_res else None

        formatted_replies = []
        for i, r in enumerate(older_replies):
            reply_dict = dict(r)
            for _k in _REPLY_PRIVATE_KEYS:
                reply_dict.pop(_k, None)
            if reply_dict.get('date'):
                try:
                    raw_date = str(reply_dict['date']).replace('Z', '+00:00')
                    dt_utc = datetime.fromisoformat(raw_date)
                    dt_jst = dt_utc + timedelta(hours=9)
                    reply_dict['date'] = dt_jst.strftime('%Y-%m-%d %H:%M:%S')
                except Exception:
                    pass
            if reply_dict.get('content'):
                try:
                    content_str = str(reply_dict['content'])
                    content_str = re.sub(r'(https?://[^\s<>]+)', r'<a href="\1" target="_blank" style="color: #38bdf8; text-decoration: underline;">\1</a>', content_str)
                    content_str = re.sub(r'&gt;&gt;(\d+)|>>(\d+)', r'<a href="#post-\1\2" class="post-anchor" onclick="scrollToPost(\1\2); return false;">&gt;&gt;\1\2</a>', content_str)
                    reply_dict['content'] = content_str
                except Exception:
                    pass
            reply_dict['is_op'] = bool(op_user_id) and reply_dict.get('user_id') == op_user_id
            if start_num is not None:
                reply_dict['post_num'] = start_num + i
            formatted_replies.append(reply_dict)

        has_more = (older_replies[0]['post_num'] > 1) if (older_replies and start_num is None) else (count_before > len(older_replies))
        return {"success": True, "replies": formatted_replies, "has_more": has_more}
    except Exception as e:
        print(f"過去レス取得エラー: {e}")
        return json_resp({"success": False, "error": "データベースエラー", "replies": [], "has_more": False}, 500)


# =========================
# 「いまの話題」: 直近50件のレスから、いま話題になっていることを抜き出す
# 外部サービスは使わず、サーバー内の単純な集計だけで行う(AIではない)。
#   1) レス本文から単語(カタカナ語/漢字語/英数字語)を取り出す
#   2) 「その単語を含むレスが何件あるか」「何人が使っているか」で話題度を決める
#   3) 話題の単語を多く含み、他のレスから返信(>>N)されたレスを代表として選ぶ
# =========================
_HOT_WINDOW = 50
_HOT_CACHE = {}          # thread_id -> (最新レスID, 期限, 結果)
_HOT_CACHE_TTL = 30      # 秒。同じスレを連打されても集計は30秒に1回だけ
_HOT_CACHE_MAX = 500

_HOT_URL_RE = re.compile(r'https?://\S+')
_HOT_ANCHOR_RE = re.compile(r'(?:&gt;|>){1,2}\s*\d+(?:\s*[-,、]\s*\d+)*')
_HOT_REF_RE = re.compile(r'(?:&gt;|>){1,2}\s*(\d+)')
_HOT_TAG_RE = re.compile(r'<[^>]+>')
_HOT_TOKEN_RE = re.compile(r'[ァ-ヶー]{2,}|[一-龥々〆]{2,}|[A-Za-z][A-Za-z0-9]{2,}|[一-龥々]')
_HOT_RETRACTED = '内容を送信取り消しされました。'

# どのスレにも出てくる語は話題ではないので除く
_HOT_STOPWORDS = set(
    '今日 昨日 明日 最近 本当 自分 今回 時間 場合 感じ 気持ち 以上 普通 全然 結構 一番 大丈夫 '
    '質問 皆さん 大体 何故 理由 意味 問題 状況 部分 内容 話題 書き込み 投稿 返信 連続 少し '
    '現在 最初 最後 必要 可能 以外 以下 同じ 他人 相手 全部 一応 絶対 完全 確認 気分 '
    'スレ スレッド レス ホント コレ ソレ アレ ドコ ダレ ナニ ヤッパリ ホントウ アリガトウ '
    'スゴイ ワカル ワカラナイ ヨロシク オハヨウ コンニチハ コンバンハ '
    '俺 草 笑 私 '
    'http https www com'.split()
)
# 動詞の語幹や機能語になりがちな1文字漢字(これらは単独では話題にしない)
_HOT_STOP_KANJI = set('行来見思言聞出入使知考作持取分合立会着居有無何今私彼他時事物人方中上下前後間気的所度回目手') 


def _hot_clean(raw):
    t = html.unescape(_HOT_TAG_RE.sub(' ', str(raw or '')))
    t = _HOT_URL_RE.sub(' ', t)
    t = _HOT_ANCHOR_RE.sub(' ', t)
    return t.strip()


def _analyze_hot_topics(rows, total_count):
    """rows: 新しい順(最大50件)のレス(dict)。total_count: スレ全体のレス数。"""
    rows = list(reversed(rows))                       # 古い順に直す
    n = len(rows)
    first_num = total_count - n + 1                   # rows[0] のレス番号
    cleaned, token_sets, authors = [], [], []
    for r in rows:
        raw = r.get('content') or ''
        if _HOT_RETRACTED in str(raw):
            cleaned.append(''); token_sets.append(set()); authors.append(None); continue
        text = _hot_clean(raw)
        cleaned.append(text)
        toks = set()
        for w in _HOT_TOKEN_RE.findall(text):
            w = w.lower() if w.isascii() else w
            if w in _HOT_STOPWORDS:
                continue
            if len(w) == 1 and w in _HOT_STOP_KANJI:
                continue
            toks.add(w)
        token_sets.append(toks)
        authors.append(r.get('poster_public_id') or r.get('user_id') or r.get('ip_address'))

    # 単語ごと: 含むレス数(df)・使った人数
    df, who = {}, {}
    for toks, a in zip(token_sets, authors):
        for w in toks:
            df[w] = df.get(w, 0) + 1
            who.setdefault(w, set()).add(a)

    scored = []
    for w, c in df.items():
        need = 3 if len(w) == 1 else 2
        if c < need:
            continue
        people = len(who[w])
        scored.append((c + 0.5 * people + 0.2 * min(len(w), 6), w, c))
    scored.sort(reverse=True)

    # 「ラーメ」と「ラーメン」のように包含関係で重複する語は、長い方を残す
    keywords = []
    for sc, w, c in scored:
        if any((w in k['word'] or k['word'] in w) and abs(k['count'] - c) <= 1 for k in keywords):
            continue
        keywords.append({'word': w, 'count': c, 'score': sc})
        if len(keywords) >= 5:
            break
    weight = {k['word']: k['score'] for k in keywords}

    # 返信された回数(>>N)
    refs = {}
    for r in rows:
        for m in _HOT_REF_RE.findall(str(r.get('content') or '')):
            refs[int(m)] = refs.get(int(m), 0) + 1

    quotes = []
    if weight:
        cand = []
        for i, text in enumerate(cleaned):
            if len(text) < 8:
                continue
            hit = sum(weight[w] for w in token_sets[i] if w in weight)
            if hit <= 0:
                continue
            num = first_num + i
            val = hit / (len(text) ** 0.5) + 1.5 * refs.get(num, 0)
            cand.append((val, num, text))
        cand.sort(reverse=True)
        for val, num, text in cand[:2]:
            one = re.sub(r'\s+', ' ', text)
            quotes.append({'num': num, 'text': one if len(one) <= 50 else one[:50] + '…'})
        quotes.sort(key=lambda q: q['num'])

    return {
        'success': True,
        'count': n,
        'keywords': [{'word': k['word'], 'count': k['count']} for k in keywords],
        'quotes': quotes,
    }


@app.get('/thread/{thread_id}/hot_topics')
async def thread_hot_topics(request: Request, thread_id: int):
    client_ip = get_client_ip(request)
    if await is_banned_request(request, client_ip):
        return json_resp({"success": False, "error": "Banned"}, 403)
    try:
        now = time.time()
        cached = _HOT_CACHE.get(thread_id)
        if cached and cached[1] > now:
            return json_resp(cached[2])

        rows, count_res = await asyncio.gather(
            execute_query(
                "SELECT id, content, user_id, poster_public_id, ip_address FROM replies "
                "WHERE thread_id = ? ORDER BY id DESC LIMIT ?",
                [thread_id, _HOT_WINDOW]
            ),
            execute_query("SELECT MAX(post_num) as cnt FROM replies WHERE thread_id = ?", [thread_id]),
        )
        total = count_res[0]['cnt'] if (count_res and count_res[0]['cnt'] is not None) else len(rows)
        result = _analyze_hot_topics([dict(r) for r in rows], total)

        if len(_HOT_CACHE) >= _HOT_CACHE_MAX:
            for k in [k for k, v in _HOT_CACHE.items() if v[1] <= now] or list(_HOT_CACHE)[:100]:
                _HOT_CACHE.pop(k, None)
        _HOT_CACHE[thread_id] = (rows[0]['id'] if rows else 0, now + _HOT_CACHE_TTL, result)
        return json_resp(result)
    except Exception as e:
        print(f"話題集計エラー: {e}")
        return json_resp({"success": False, "error": "集計に失敗しました"}, 500)


# --- リアルタイム自動更新用API ---
@app.get('/thread/{thread_id}/get_new_replies')
async def get_new_replies(request: Request, thread_id: int):
    client_ip = get_client_ip(request)
    if await is_banned_request(request, client_ip):
        return json_resp({"success": False, "error": "Banned"}, 403)

    try:
        after_id = int(request.query_params.get('after_id', 0))
    except (TypeError, ValueError):
        after_id = 0
    try:
        replies = await execute_query(
            """SELECT r.*, u.icon_path AS icon_path
               FROM replies r
               LEFT JOIN users u ON u.public_id = r.poster_public_id
               WHERE r.thread_id = ? AND r.id > ?
               ORDER BY r.id ASC""",
            [thread_id, after_id]
        )
        if not replies:
            replies = []
        await _attach_reply_fonts(replies)

        thread_res = await execute_query("SELECT ip_address, user_id FROM threads WHERE id = ?", [thread_id])
        op_user_id = resolve_op_user_id(thread_res[0]) if thread_res else None

        start_num = None
        if replies and any(r.get('post_num') is None for r in replies):     # 未採番の行があるときだけ数える
            total_count_res = await execute_query("SELECT COUNT(*) as cnt FROM replies WHERE thread_id = ?", [thread_id])
            total_reply_count = total_count_res[0]['cnt'] if total_count_res else 0
            start_num = total_reply_count - len(replies) + 1

        formatted_replies = []
        for idx, r in enumerate(replies):
            reply_dict = dict(r)
            for _k in _REPLY_PRIVATE_KEYS:
                reply_dict.pop(_k, None)
            if reply_dict.get('date'):
                try:
                    raw_date = str(reply_dict['date']).replace('Z', '+00:00')
                    dt_utc = datetime.fromisoformat(raw_date)
                    dt_jst = dt_utc + timedelta(hours=9)
                    reply_dict['date'] = dt_jst.strftime('%Y-%m-%d %H:%M:%S')
                except Exception:
                    pass

            if reply_dict.get('content'):
                try:
                    content_str = str(reply_dict['content'])
                    # 1. URLのリンク化
                    content_str = re.sub(
                        r'(https?://[^\s<>]+)',
                        r'<a href="\1" target="_blank" style="color: #38bdf8; text-decoration: underline;">\1</a>',
                        content_str
                    )
                    # 2. >>数字 のアンカーリンク化を追加
                    content_str = re.sub(
                        r'&gt;&gt;(\d+)|>>(\d+)',
                        r'<a href="#post-\1\2" class="post-anchor" onclick="scrollToPost(\1\2); return false;">&gt;&gt;\1\2</a>',
                        content_str
                    )
                    reply_dict['content'] = content_str
                except Exception:
                    pass

            reply_dict['is_op'] = bool(op_user_id) and reply_dict.get('user_id') == op_user_id
            if start_num is not None:
                reply_dict['post_num'] = start_num + idx
            formatted_replies.append(reply_dict)

        return {"success": True, "replies": formatted_replies}
    except Exception as e:
        print(f"新着レス取得エラー: {e}")
        return json_resp({"success": False, "error": "データベースエラー", "replies": []}, 500)


@app.api_route('/thread/{thread_id}', methods=['GET', 'POST'])
async def thread_view(request: Request, thread_id: int):
    client_ip = get_client_ip(request)
    if await is_banned_request(request, client_ip):
        return (error_page("あなたはアクセス禁止（BAN）されています。", 403) if request.method == 'GET' else text_resp("あなたはアクセス禁止（BAN）されています。", 403))

    # ログイン中の会員がスレを開いたら、お気に入りの「最後に開いた日時」を更新(表示を待たせないよう裏で実行)
    if request.method == 'GET' and request.session.get('member_id'):
        asyncio.create_task(_touch_favorite_opened(request.session.get('member_id'), thread_id))

    if request.method == 'POST':
        form = await request.form()
        content = form.get('content') or ""

        if len(content) > 500:
            return json_resp({"success": False, "error": "500文字以内で入力してください。"}, 400)

        author_input = form.get('author') or "名無しさん"

        if "#" in author_input:
            parts = author_input.split("#", 1)
            name_part = parts[0][:20]
            pass_part = parts[1]
            author_input = f"{name_part}#{pass_part}"
        else:
            author_input = author_input[:20]

        if author_input.strip() == "あぼーん":
            author_input = "名無しさん"

        content = filter_ng_words(content)
        author_input = filter_ng_words(author_input)

        staff_role = get_staff_role(request)

        if staff_role:
            author_input = request.session.get('staff_name')
            is_admin = can_manage_board(request)
            user_id = "STAFF"
            role_to_save = staff_role
        else:
            is_admin = False
            role_to_save = None
            if "#" in author_input:
                name_part, _ = author_input.split("#", 1)
                author_input = html.escape(name_part) or "名無しさん"
            else:
                author_input = html.escape(author_input)
            member_public_id = await get_member_public_id(request)
            user_id = member_public_id if member_public_id else get_daily_user_id(client_ip)

        poster_public_id = await get_member_public_id(request)

        content = html.escape(content)
        content = re.sub(r'&gt;&gt;(\d+)', r'>>\1', content)

        # サイレントBAN: 保存・画像アップロード・ポイント付与・配信をすべて飛ばし、本人にだけ偽のレスを返す
        seasoned = False
        if not staff_role:
            seasoned = await member_is_seasoned(request, poster_public_id)
        if not staff_role and await is_shadow_banned(
                request.cookies.get('user_bbs_token'), request.cookies.get(BAN_DEV_COOKIE), poster_public_id,
                trust_member=bool(poster_public_id and seasoned)):
            _up = form.get('image')
            if not (content.strip() or (_up is not None and getattr(_up, 'filename', ''))):
                return json_resp({"success": False, "error": "書き込み内容が空です。"}, 400)   # 本物と同じ挙動
            return await _shadow_post_response(request, thread_id, author_input, content, user_id, poster_public_id)

        now = time.time()
        if not staff_role:
            # 連投・同文コピペ・機械的な間隔・攻撃時の新規端末を、IPではなく「端末(cookie)」単位で判定する。
            # (従来の「IPごとに3秒」は、Webプロキシ・学校・モバイル回線の共有IPで無関係な人同士が止め合っていた)
            # 登録したての会員(試用期間中)は「常連」ではなく新規端末と同じ枠で絞る。昇格条件は member_is_seasoned を参照。
            flood = await flood_guard.check_post(
                client_ip, request.cookies.get('user_bbs_token'), request.cookies.get(BAN_DEV_COOKIE),
                content, thread_id, is_member=seasoned,
                form_token=form.get('ft'), honeypot=form.get('hp_x9'),
                turnstile_token=form.get('cf-turnstile-response'))
            if flood.action == 'ok':
                _auto_shadow_forgive(request, poster_public_id)
            if flood.action != 'ok':
                # ほぼ確実にボットの違反は、エラーを返さずサイレントBANに切り替える(この投稿にも偽の成功を返す)
                if await _maybe_auto_shadow(request, flood, poster_public_id, seasoned):
                    return await _shadow_post_response(request, thread_id, author_input, content, user_id, poster_public_id)
                _body, _status = flood_guard.decision_response(flood)
                return json_resp(_body, _status)

        image_url = ""
        upload = form.get('image')
        if upload is not None and getattr(upload, 'filename', ''):
            # 画像砲対策: 画像の連投はIP・端末(cookie)・サイト全体の3つの面で制限する(運営は対象外)
            if not staff_role:
                img_wait = security_guard.image_rate_check(client_ip, request.cookies.get('user_bbs_token'))
                if img_wait:
                    return json_resp({"success": False, "error": f"画像の投稿が多すぎます。{img_wait}秒ほど待ってからお試しください。"}, 429)
            try:
                orig_filename = secure_filename(upload.filename)
                orig_ext = os.path.splitext(orig_filename)[1]
                raw_bytes = await upload.read()
                if len(raw_bytes) > security_guard.MAX_UPLOAD_BYTES:
                    return json_resp({"success": False, "error": "画像は10MB以下にしてください。"}, 413)
                # CPUバウンドな画像処理はイベントループを塞がないようスレッドプールへ逃がす(同時実行数は制限)
                processed_bytes, new_ext = await security_guard.run_image_job(process_reply_image, raw_bytes, orig_ext)
                unique_filename = f"{uuid.uuid4()}{new_ext}"
                content_type = _EXT_MIME.get(new_ext, 'application/octet-stream')
                await run_in_threadpool(
                    s3_client.upload_fileobj, io.BytesIO(processed_bytes), R2_BUCKET_NAME, unique_filename,
                    # UUIDファイル名で不変のためブラウザ・nginx側で長期キャッシュさせ、SATA SSDからの読み出しを削減
                    ExtraArgs={'ContentType': content_type,
                               'CacheControl': 'public, max-age=31536000, immutable'}
                )
                image_url = f"{R2_PUBLIC_URL.rstrip('/')}/{unique_filename}"   # 配信はnginxがSATA SSD上のオブジェクトから返す
            except security_guard.ImageBusy:
                return json_resp({"success": False, "error": "画像の処理が混み合っています。少し待ってからもう一度お試しください。"}, 503)
            except ValueError:
                print("投稿画像処理エラー: 不正な画像ファイルのためアップロードをスキップしました")
            except Exception as e:
                print(f"R2 Upload Error: {e}")

        if content.strip() or image_url:
            # 同一クライアントから同じレスが短時間に二重送信された場合を防止。
            # フロント側の二重イベント登録や通信リトライがあってもDBへ二重保存しない。
            reply_signature = hashlib.sha256(
                f"{thread_id}|{client_ip}|{author_input}|{content}|{image_url}".encode('utf-8')
            ).hexdigest()
            signature_now = time.time()
            previous_signature_time = LAST_REPLY_SIGNATURES.get(reply_signature)
            if previous_signature_time is not None and signature_now - previous_signature_time < 5:
                return json_resp({"success": False, "duplicate": True, "error": "同じ内容が連続して送信されたため、重複投稿を防止しました。"}, 409)

            try:
                await execute_query(
                    """INSERT INTO replies (thread_id, author, content, user_id, is_admin, role, image_url, ip_address, poster_public_id, visitor_token, visitor_dev, device_hash, fp, post_num) 
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, (SELECT COALESCE(MAX(post_num), 0) + 1 FROM replies WHERE thread_id = ?))""",
                    [thread_id, author_input, content, user_id, 1 if is_admin else 0, role_to_save, image_url, client_ip, poster_public_id,
                     request.cookies.get('user_bbs_token'), request.cookies.get(BAN_DEV_COOKIE), get_device_hash(request.headers), get_fp(request.cookies),
                     thread_id]
                )
                LAST_REPLY_SIGNATURES[reply_signature] = signature_now
                if len(LAST_REPLY_SIGNATURES) > 20000:      # 二重送信の判定は数秒で足りる。上限を超えたら古いものから捨てる
                    for _k in [k for k, v in LAST_REPLY_SIGNATURES.items() if signature_now - v > 10]:
                        LAST_REPLY_SIGNATURES.pop(_k, None)
                    if len(LAST_REPLY_SIGNATURES) > 20000:
                        for _k in sorted(LAST_REPLY_SIGNATURES, key=LAST_REPLY_SIGNATURES.get)[:len(LAST_REPLY_SIGNATURES) - 10000]:
                            LAST_REPLY_SIGNATURES.pop(_k, None)
                res = await execute_query("SELECT * FROM replies WHERE thread_id = ? ORDER BY id DESC LIMIT 1", [thread_id])
                new_reply = res[0] if res else None
                if new_reply:
                    if new_reply.get('date'):
                        dt_utc = datetime.fromisoformat(new_reply['date'].replace('Z', '+00:00'))
                        dt_jst = dt_utc + timedelta(hours=9)
                        new_reply['date'] = dt_jst.strftime('%Y-%m-%d %H:%M:%S')

                    if new_reply.get('content'):
                        content_str = str(new_reply['content'])
                        content_str = re.sub(r'(https?://[^\s<>]+)', r'<a href="\1" target="_blank" style="color: #38bdf8; text-decoration: underline;">\1</a>', content_str)
                        content_str = re.sub(r'&gt;&gt;(\d+)|>>(\d+)', r'<a href="#post-\1\2" class="post-anchor" onclick="scrollToPost(\1\2); return false;">&gt;&gt;\1\2</a>', content_str)
                        new_reply['content'] = content_str

                    # スレ主判定用のスレ情報・通し番号用の総数・投稿者アイコンは互いに
                    # 依存しないD1問い合わせ(+セッションキャッシュ)なので並列に投げる。
                    # return_exceptions=Trueで、どれか1つが失敗しても他の結果は活かす
                    # (旧実装の「クエリごとにtry/exceptでフォールバック」と同じ耐障害性を保つ)。
                    new_reply['is_op'] = False
                    new_reply['post_num'] = None
                    new_reply['icon_path'] = None

                    gather_tasks = [
                        execute_query("SELECT ip_address, user_id FROM threads WHERE id = ?", [thread_id]),
                        execute_query("SELECT MAX(post_num) as cnt FROM replies WHERE thread_id = ?", [thread_id]),
                    ]
                    if poster_public_id:
                        gather_tasks.append(get_member_icon_path(request))

                    gather_results = await asyncio.gather(*gather_tasks, return_exceptions=True)

                    thread_res = gather_results[0]
                    if not isinstance(thread_res, Exception) and thread_res:
                        op_user_id = resolve_op_user_id(thread_res[0])
                        new_reply['is_op'] = bool(op_user_id) and new_reply.get('user_id') == op_user_id
                        # スレ主本人の投稿かどうか(ポイント付与の判定用)。
                        # スタッフ(管理者など)としてレスすると replies.user_id が "STAFF" になり、
                        # スレ主のID(会員のpublic_id)と一致しないため、上の is_op だけだと
                        # 「スレ主が自分のスレにレスしてもポイントが付く」不具合になる。
                        # そこで、投稿者の会員public_idがスレ主のIDと同じかも合わせて確認する。
                        is_owner_post = new_reply['is_op'] or bool(
                            poster_public_id and op_user_id and poster_public_id == op_user_id
                        )
                        # ゲスト(会員ログインなし・スタッフでもない)のレスはポイント付与の対象外。
                        # ゲストは使い捨てで作れるため、スレ主の自作自演によるポイント稼ぎを防ぐ。
                        is_guest_post = (not poster_public_id) and (not staff_role)
                        if op_user_id and not is_owner_post and not is_guest_post:
                            # 自分が立てたスレに「自分以外の会員(またはスタッフ)」がレスした場合のみスレ主にポイント付与。
                            await _award_thread_reply_points(thread_id, op_user_id, new_reply['id'])

                    total_count_res = gather_results[1]
                    # 自分のレス行に保存された番号があればそれを使う(無いときだけ、最大番号で補う)
                    if (new_reply.get('post_num') is None and not isinstance(total_count_res, Exception)
                            and total_count_res and total_count_res[0]['cnt'] is not None):
                        new_reply['post_num'] = total_count_res[0]['cnt']

                    # アバターURL: 投稿者が会員ならセッションキャッシュから取得(DB再問い合わせ不要)。
                    # ゲスト/STAFF投稿の場合はNoneのままでフロント側がフォールバック表示する。
                    if poster_public_id and len(gather_results) > 2 and not isinstance(gather_results[2], Exception):
                        new_reply['icon_path'] = gather_results[2]

                    # 投稿者が適用中のフォントも、この1件のレスに反映する。
                    await _attach_reply_fonts([new_reply])

                    await manager.broadcast(thread_id, new_reply)
                    return {"success": True, "reply": new_reply}
            except Exception as e:
                print(f"レス保存エラー: {e}")
                return json_resp({"success": False, "error": "データベースエラーが発生しました。"}, 500)
        return json_resp({"success": False, "error": "書き込み内容が空です。"}, 400)

    try:
        # スレッド本体・合計レス数・直近レス一覧はお互いに依存しないので、
        # 逐次awaitではなくasyncio.gatherでD1へ並列に投げる。
        # (D1クエリ1本ごとにCloudflare APIへの往復が発生するため、直列だと
        # 待ち時間が単純に足し算になっていた)
        # D1のAPI応答サイズ制限対策として、直近分だけ取得する(古い順に並べ直す)
        # 初回表示はテンプレート描画・転送量・体感速度への影響が大きいため、
        # 必要最小限だけ取得し、残りは「もっと見る」ボタンの追加取得に任せる。
        RECENT_REPLIES_LIMIT = 300
        thread_res, replies_res = await asyncio.gather(
            execute_query("SELECT * FROM threads WHERE id = ?", [thread_id]),
            execute_query(
                """SELECT r.*, u.icon_path AS icon_path
                   FROM replies r
                   LEFT JOIN users u ON u.public_id = r.poster_public_id
                   WHERE r.thread_id = ?
                   ORDER BY r.id DESC LIMIT ?""",
                [thread_id, RECENT_REPLIES_LIMIT]
            ),
        )
        if not thread_res:
            return (error_page("スレッドが見つかりません", 404) if request.method == 'GET' else text_resp("スレッドが見つかりません", 404))
        thread = thread_res[0]
        thread['tags_list'] = _parse_tags(thread.get('tags'))

        # 取得上限(300件)に届かなかったなら、そのスレの全レスを取得できているので件数 = 取得行数。
        # この場合は重い COUNT(*) を省く(上限に届いた/0件のときだけ従来どおり数える)。
        loaded_replies = list(reversed(replies_res)) if replies_res else []
        if loaded_replies and all(r.get('post_num') is not None for r in loaded_replies):
            # 保存済みの通し番号を使う。一番新しいレスの番号 = 総数(数え直さないので、20万レスでも軽い)
            total_reply_count = loaded_replies[-1]['post_num']
        else:
            if replies_res and len(replies_res) < RECENT_REPLIES_LIMIT:
                count_res = [{'cnt': len(replies_res)}]
            else:
                count_res = await execute_query("SELECT COUNT(*) as cnt FROM replies WHERE thread_id = ?", [thread_id])
            total_reply_count = count_res[0]['cnt'] if count_res else 0
            start_num = total_reply_count - len(loaded_replies) + 1
            for i, r in enumerate(loaded_replies):
                r['post_num'] = start_num + i

        thread['replies'] = loaded_replies
        thread['total_reply_count'] = total_reply_count
        thread['has_older'] = total_reply_count > len(loaded_replies)

        # 投稿者が適用中のフォント(取引所で購入したもの)をレスに紐づける。
        # 誰から見ても同じ見た目になるよう、閲覧者のログイン状態に関係なく解決する。
        await _attach_reply_fonts(thread['replies'])

        for r in thread['replies']:
            if r.get('date'):
                dt_utc = datetime.fromisoformat(r['date'].replace('Z', '+00:00'))
                dt_jst = dt_utc + timedelta(hours=9)
                r['date'] = dt_jst.strftime('%Y-%m-%d %H:%M:%S')
            if r.get('content'):
                content_str = str(r['content'])
                content_str = re.sub(r'(https?://[^\s<>]+)', r'<a href="\1" target="_blank" style="color: #38bdf8; text-decoration: underline;">\1</a>', content_str)
                content_str = re.sub(r'&gt;&gt;(\d+)|>>(\d+)', r'<a href="#post-\1\2" class="post-anchor" onclick="scrollToPost(\1\2); return false;">&gt;&gt;\1\2</a>', content_str)
                r['content'] = content_str

        op_user_id = resolve_op_user_id(thread)
        for r in thread['replies']:
            r['is_op'] = bool(op_user_id) and r.get('user_id') == op_user_id
    except Exception as e:
        print(f"スレッド読み込みエラー: {e}")
        return (error_page("データベースエラーが発生しました", 500) if request.method == 'GET' else text_resp("データベースエラーが発生しました", 500))

    is_admin_user = can_manage_board(request)
    user_token = request.cookies.get('user_bbs_token')
    is_new_user = False
    if not user_token:
        user_token = str(uuid.uuid4())
        is_new_user = True

    location_key = f"thread_{thread_id}"
    # 閲覧人数更新・ログイン中会員情報・未読DM件数も互いに依存しないので並列化する
    active_count, current_member, unread_dm_count = await asyncio.gather(
        update_and_get_user_counts(user_token, location_key, request),
        get_current_member(request),
        get_unread_dm_count(request),
    )

    # 取引所で購入・適用した壁紙/フォントを自分の画面に反映する
    market_equipped = None
    if current_member:
        try:
            market_equipped = await market_service.get_equipped(current_member['id'])
        except Exception as ee:
            print(f"適用アイテム取得エラー(thread): {ee}")

    response = templates.TemplateResponse(request, 'thread.html', {
        'thread': thread,
        'is_admin_user': is_admin_user,
        'can_hide_replies': can_access_dashboard(request),
        'can_delete_replies': can_moderate_from_dashboard(request),
        'active_count': active_count,
        'back_to_board': "/?tab=threads",
        'op_user_id': op_user_id,
        'current_member': current_member,
        'report_reasons': REPORT_REASONS,
        'unread_dm_count': unread_dm_count,
        'current_member_json': json.dumps(current_member, ensure_ascii=False) if current_member else 'null',
        'market_equipped': market_equipped,
        # レスで実際に使われているフォント(@font-face定義用)
        'thread_fonts': _collect_thread_fonts(thread['replies']),
        'form_token': flood_guard.issue_form_token(),
        'turnstile_sitekey': flood_guard.TURNSTILE_SITEKEY,
    })

    if is_new_user:
        response.set_cookie('user_bbs_token', user_token, max_age=60 * 60 * 24 * 365, httponly=True)

    return response


@app.post('/thread/{thread_id}/delete_thread')
async def delete_thread(request: Request, thread_id: int):
    if not can_manage_board(request):
        return text_resp("権限がありません", 403)
    try:
        await _remove_thread_with_points(thread_id)
    except Exception as e:
        print(f"スレッド削除エラー: {e}")
    return RedirectResponse(url='/', status_code=303)


@app.post('/api/reply/{reply_id}/retract')
async def api_reply_retract(request: Request, reply_id: int):
    """自分が書いたレスを送信取り消しする。本文は「内容を送信取り消しされました。」に置き換わり、
    画像は消える。レス番号やアンカーがずれないよう、レス自体は残す。会員本人のみ可能。"""
    member_id, err = await _require_member(request)
    if err:
        return err
    my_public_id = await get_member_public_id(request)
    rows = await execute_query(
        "SELECT id, thread_id, poster_public_id, content, image_url FROM replies WHERE id = ?", [reply_id]
    )
    if not rows:
        return json_resp({"success": False, "error": "レスが見つかりません。"}, 404)
    r = rows[0]
    if not my_public_id or r.get('poster_public_id') != my_public_id:
        return json_resp({"success": False, "error": "自分のレスだけ取り消せます。"}, 403)
    if (r.get('content') or '') == RETRACTED_TEXT:
        return json_resp({"success": False, "error": "すでに取り消されています。"}, 400)

    try:
        await execute_query(
            "UPDATE replies SET content = ?, image_url = ? WHERE id = ? AND poster_public_id = ?",
            [RETRACTED_TEXT, '', reply_id, my_public_id]
        )
    except Exception as e:
        print(f"レス取り消しエラー: {e}")
        return json_resp({"success": False, "error": "取り消しに失敗しました。"}, 500)

    await _delete_r2_key(_r2_key_from_url(r.get('image_url') or ''))
    # 取り消されたレスも、スレ主のポイントに含めない
    _schedule_revoke_rows(await _fetch_reply_bonus_rows("r.id = ?", [reply_id]), '送信取り消しされたレス')
    # そのスレを見ている全員の画面にも反映する
    await manager.broadcast_event(r['thread_id'], {
        "type": "reply_retracted", "reply_id": reply_id, "text": RETRACTED_TEXT,
    })
    return {"success": True, "text": RETRACTED_TEXT}


ADMIN_DELETED_TEXT = 'この書き込みは管理員によって削除されました。'
ADMIN_BANNED_TEXT = 'この書き込みは管理員によってBANされました。'


HIDDEN_TEXT = 'この書き込みは管理員によって非表示にされました。'


async def _purge_hidden(reply_ids: list):
    """非表示のために退避してあった原文と画像(R2)を完全に消す(復元できなくなる)。
    レスの完全削除・スレ削除・スレ主BANの前に呼ぶ。退避が無いレスは何もしない。"""
    if not reply_ids:
        return
    try:
        ph = ",".join("?" * len(reply_ids))
        rows = await execute_query(
            f"SELECT reply_id, image_url FROM hidden_replies WHERE reply_id IN ({ph})", list(reply_ids)) or []
        if not rows:
            return
        await execute_query(f"DELETE FROM hidden_replies WHERE reply_id IN ({ph})", list(reply_ids))
        for r in rows:
            try:
                await _delete_r2_key(_r2_key_from_url(r.get('image_url') or ''))
            except Exception as e:
                print(f"非表示レスの画像削除エラー(reply={r.get('reply_id')}): {e}")
    except Exception as e:
        print(f"非表示レスの退避データ削除エラー: {e}")


async def _purge_hidden_in_thread(thread_id: int):
    try:
        rows = await execute_query("SELECT id FROM replies WHERE thread_id = ?", [thread_id]) or []
        await _purge_hidden([r['id'] for r in rows])
    except Exception as e:
        print(f"スレ内の非表示レス削除エラー(thread={thread_id}): {e}")


async def _hide_reply(reply_id: int, by: str, allow_staff: bool = False):
    """レスを「非表示」にする(完全削除ではない)。原文・名前・画像URLを hidden_replies に退避し、
    画面上は差し替え表示にする。画像ファイル(R2)は消さない。管理者はあとから復元か完全削除を選べる。
    ポイント(レスボーナス)の取り消しもここでは行わない(完全削除したときに _abone_reply が行う)。
    戻り値: (ok, メッセージ, HTTPステータス)"""
    rows = await execute_query(
        "SELECT thread_id, author, content, user_id, is_admin, image_url, role FROM replies WHERE id = ?", [reply_id])
    if not rows:
        return False, "対象のレスが見つかりません。", 404
    r = rows[0]
    if not allow_staff and (r.get('role') or r.get('user_id') == 'STAFF'):
        return False, "スタッフの書き込みは非表示にできません。", 403
    already = await execute_query("SELECT 1 FROM hidden_replies WHERE reply_id = ?", [reply_id])
    if already:
        return True, "既に非表示です。", 200
    if r.get('user_id') == '???':
        return False, "既に削除されたレスです。", 409
    tid = r['thread_id']
    await execute_query(
        "INSERT OR IGNORE INTO hidden_replies (reply_id, author, content, user_id, is_admin, image_url, hidden_by) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [reply_id, r.get('author'), r.get('content'), r.get('user_id'), r.get('is_admin') or 0,
         r.get('image_url') or '', by])
    await execute_query(
        "UPDATE replies SET author = ?, content = ?, user_id = ?, is_admin = ?, image_url = ? WHERE id = ?",
        ['非表示', HIDDEN_TEXT, '???', 0, '', reply_id])
    _HOT_CACHE.pop(tid, None)
    try:
        await manager.broadcast_thread_event(tid, {
            "type": "reply_deleted", "reply_id": reply_id, "author": "非表示", "text": HIDDEN_TEXT, "image_url": "",
        })
        await manager.broadcast_thread_event(tid, {"type": "reply_retracted", "reply_id": reply_id, "text": HIDDEN_TEXT})
    except Exception as e:
        print(f"レス非表示の即時配信エラー(reply={reply_id}): {e}")
    return True, "", 200


async def _restore_reply(reply_id: int):
    """非表示にしたレスを元に戻す。戻り値: (ok, メッセージ, HTTPステータス)"""
    rows = await execute_query(
        "SELECT author, content, user_id, is_admin, image_url FROM hidden_replies WHERE reply_id = ?", [reply_id])
    if not rows:
        return False, "非表示のレスが見つかりません(既に復元・削除された可能性があります)。", 404
    h = rows[0]
    cur = await execute_query("SELECT thread_id FROM replies WHERE id = ?", [reply_id])
    if not cur:
        await execute_query("DELETE FROM hidden_replies WHERE reply_id = ?", [reply_id])
        return False, "元のレスが既に存在しません。", 404
    tid = cur[0]['thread_id']
    await execute_query(
        "UPDATE replies SET author = ?, content = ?, user_id = ?, is_admin = ?, image_url = ? WHERE id = ?",
        [h.get('author'), h.get('content'), h.get('user_id'), h.get('is_admin') or 0, h.get('image_url') or '', reply_id])
    await execute_query("DELETE FROM hidden_replies WHERE reply_id = ?", [reply_id])
    _HOT_CACHE.pop(tid, None)
    try:
        await manager.broadcast_thread_event(tid, {
            "type": "reply_deleted", "reply_id": reply_id, "author": h.get('author'),
            "text": h.get('content'), "image_url": h.get('image_url') or "",
        })
    except Exception as e:
        print(f"レス復元の即時配信エラー(reply={reply_id}): {e}")
    return True, "", 200


async def _abone_reply(reply_id: int, text: str, thread_id=None) -> bool:
    """管理者によるレスの削除(あぼーん化)。DBの更新に加えて、次の3つを必ず行う。
      ① 画像ファイル(R2)の実体も削除する(URLを知っていれば見られる状態を残さない)
      ② そのスレを見ている全員の画面へ即時に配信する(リロード不要。複数workerでもRedis経由で届く)
      ③ 「話題のレス」のキャッシュ(30秒)を捨てる(削除したレスの内容が残らないように)
    戻り値: 実際に更新できたか。"""
    rows = await execute_query("SELECT thread_id, image_url FROM replies WHERE id = ?", [reply_id])
    if not rows:
        return False
    tid = rows[0]['thread_id']
    if thread_id is not None and int(thread_id) != int(tid):
        return False
    # 「非表示」にしてあったレスなら、退避してある原文と画像(R2)もここで完全に消す
    await _purge_hidden([reply_id])
    await execute_query(
        """UPDATE replies SET author = ?, content = ?, user_id = ?, is_admin = ?, image_url = ? 
           WHERE id = ?""",
        ['あぼーん', text, '???', 0, '', reply_id]
    )
    _HOT_CACHE.pop(tid, None)
    # 削除されたレスは、スレ主のポイントに含めない(付与済みのレスボーナスを取り消す)
    _schedule_revoke_rows(await _fetch_reply_bonus_rows("r.id = ?", [reply_id]), '削除されたレス')
    try:
        await _delete_r2_key(_r2_key_from_url(rows[0].get('image_url') or ''))
    except Exception as e:
        print(f"削除レスの画像削除エラー(reply={reply_id}): {e}")
    try:
        # reply_deleted: 名前・本文・画像をまとめて差し替える新しいイベント。
        # reply_retracted: 既存の画面でも本文が即座に置き換わるよう、従来のイベントも併せて送る(同じ内容なので二重に適用されても問題ない)。
        await manager.broadcast_thread_event(tid, {
            "type": "reply_deleted", "reply_id": reply_id, "author": "あぼーん", "text": text, "image_url": "",
        })
        await manager.broadcast_thread_event(tid, {
            "type": "reply_retracted", "reply_id": reply_id, "text": text,
        })
    except Exception as e:
        print(f"レス削除の即時配信エラー(reply={reply_id}): {e}")
    return True


@app.post('/thread/{thread_id}/delete/{reply_id}')
async def delete_reply(request: Request, thread_id: int, reply_id: int):
    if not can_manage_board(request):
        return text_resp("権限がありません", 403)
    try:
        await _abone_reply(reply_id, ADMIN_DELETED_TEXT, thread_id)
    except Exception as e:
        print(f"レス削除エラー: {e}")
    return RedirectResponse(url=f'/thread/{thread_id}', status_code=303)


# =========================
# BANの挙動
#   ・アカウントがある相手   → アカウントを削除する
#   ・アカウントが無い相手   → 強力BAN(cookie2本 + IP[IPv6は/64]+端末特徴のペア。詳細は「強化BAN(ゲスト向け)」節)
# =========================

# Trueにすると、アカウント削除と同時にIPもBANする(通常はFalse)。
# モバイル回線はIPを多数のユーザーで共有しているため、会員のBANでIPまで塞ぐと無関係な人を巻き込みやすい。
BAN_MEMBER_ALSO_BANS_IP = False

_SAFE_IDENT_RE = re.compile(r'^[A-Za-z0-9_]+$')


async def apply_strong_ban(ip, token, reason, dev_token=None, device_hash=None, fp=None):
    """アカウントを持たない相手への強力BAN(その人だけを対象にする)。
    ・cookie 2本(user_bbs_token / bbs_dev)をbanned_tokensへ
    ・IP(IPv6は/64) + 端末特徴ハッシュのペアをbanned_devicesへ(cookieを消しても同一回線なら書き込めない)
    ・IP単独のBANはしない(共有回線の無関係な人を巻き込むため)。ただし識別子が何も無いときだけ従来方式にフォールバック
    BANされた人が後から使った別の識別子は、アクセス時に自動で紐づく(_bind_banned_identity)。
    登録・ログインもBAN判定を通るため、アカウントを作ってのBAN逃れもできない。"""
    have_identity = bool(_valid_token(token) or _valid_token(dev_token) or (ip and device_hash))
    await _bind_banned_identity(ip, token, dev_token, device_hash, reason, fp)
    if ip and not have_identity and BAN_FALLBACK_IP_ONLY:
        for key in {ip, ban_ip_key(ip)}:
            await execute_query("INSERT OR IGNORE INTO banned_ips (ip_address) VALUES (?)", [key])
        _BANNED_IP_CACHE.pop(ip, None)
    _BANNED_VISITOR_CACHE.clear()


async def _remove_user_row(conn, uid: int):
    """usersの1行を削除する。FK制約で拒否された場合は、usersを参照している
    子テーブルを(FK宣言から自動検出して)整理してから再試行する。"""
    try:
        await conn.execute("DELETE FROM users WHERE id = ?", [uid])
        return
    except Exception as e:
        if 'FOREIGN KEY' not in str(e).upper():
            raise

    cur = await conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    tables = [r[0] for r in await cur.fetchall()]
    await cur.close()
    for t in tables:
        if not _SAFE_IDENT_RE.match(t) or t == 'users':
            continue
        cur = await conn.execute(f'PRAGMA foreign_key_list("{t}")')
        fks = [r for r in await cur.fetchall() if r[2] == 'users']
        await cur.close()
        if not fks:
            continue
        cur = await conn.execute(f'PRAGMA table_info("{t}")')
        notnull = {r[1]: bool(r[3]) for r in await cur.fetchall()}
        await cur.close()
        for fk in fks:
            col = fk[3]
            if not _SAFE_IDENT_RE.match(col):
                continue
            if notnull.get(col):
                await conn.execute(f'DELETE FROM "{t}" WHERE "{col}" = ?', [uid])
            else:
                await conn.execute(f'UPDATE "{t}" SET "{col}" = NULL WHERE "{col}" = ?', [uid])
    await conn.execute("DELETE FROM users WHERE id = ?", [uid])


async def delete_member_account(public_id: str, reason: str) -> str:
    """会員アカウントを削除する。
    戻り値: 'deleted'(完全削除) / 'disabled'(削除できず無効化) / 'not_found'(該当アカウント無し) / 'protected'(スタッフ)
    投稿済みのレスは残る(必要なら別途削除)。BAN済み会員の墓石(banned_members)は残し、
    削除前から残っているログインセッションを無効化するために使う。"""
    res = await execute_query("SELECT id, role FROM users WHERE public_id = ?", [public_id])
    if not res:
        return 'not_found'
    uid = res[0]['id']
    if (res[0].get('role') or 'user') != 'user':
        return 'protected'

    await execute_query(
        "INSERT OR IGNORE INTO banned_members (public_id, reason, banned_at) VALUES (?, ?, ?)",
        [public_id, f'account_deleted:{reason}', datetime.utcnow().isoformat()]
    )

    conn = await _get_db_conn()
    async with _db_lock:
        try:
            # FK宣言が無くても確実に消しておきたい、既知のユーザー紐づきデータ
            for table, col in (
                ("follows", "follower_id"), ("follows", "followee_id"),
                ("blocks", "blocker_id"), ("blocks", "blocked_id"),
                ("group_members", "user_id"),
                ("login_bonus_state", "user_id"),
                ("email_tokens", "user_id"),
            ):
                await conn.execute(f"DELETE FROM {table} WHERE {col} = ?", [uid])
            await _remove_user_row(conn, uid)
            await conn.commit()
            outcome = 'deleted'
        except Exception as e:
            await conn.rollback()
            print(f"アカウント削除エラー(無効化にフォールバック): {e}")
            try:
                # 削除できない場合はログイン不能にして個人情報だけ消す
                await conn.execute(
                    "UPDATE users SET username = ?, password_hash = '!', email = NULL, email_verified = 0 WHERE id = ?",
                    [f'deleted_{public_id}', uid]
                )
                await conn.commit()
                outcome = 'disabled'
            except Exception as e2:
                await conn.rollback()
                print(f"アカウント無効化エラー: {e2}")
                outcome = 'disabled'  # 墓石は作成済みなのでアクセスは遮断される
    _LOGIN_BONUS_CLAIMED.pop(uid, None)
    return outcome


async def _reply_point_was_awarded(reply_id):
    """そのレスで「スレ主へのレスボーナス」が実際に付与されていたか。True/False、台帳から調べられなければ None。
    台帳(point_history)の冪等キー(thread_reply:{レスID})を見る(ポイントの台帳はアプリと同じDBにある)。"""
    try:
        rows = await execute_query("SELECT 1 FROM point_history WHERE idempotency_key = ? LIMIT 1", [f'thread_reply:{reply_id}'])
        return bool(rows)
    except Exception:
        return None


_REPLY_BONUS_SELECT = (
    "SELECT r.id AS reply_id, r.thread_id AS thread_id, r.poster_public_id AS poster, t.user_id AS op "
    "FROM replies r JOIN threads t ON t.id = r.thread_id "
)


async def _fetch_reply_bonus_rows(where_sql: str, params: list) -> list:
    """取り消しの候補になるレス(レスID・スレID・投稿者・スレ主)を取り出す。
    スレを削除する前に呼んでおく必要がある(削除後はスレ主を調べられなくなる)。"""
    try:
        return await execute_query(_REPLY_BONUS_SELECT + f"WHERE {where_sql} ORDER BY r.id LIMIT 5000", params) or []
    except Exception as e:
        print(f"ポイント取り消し候補の取得エラー: {e}")
        return []


async def _revoke_reply_bonus_rows(rows: list, label: str) -> int:
    """レスに付いていたスレ主へのレスボーナス(THREAD_REPLY_POINTS)を取り消す。BAN・削除・スレ削除の共通の中核。
    ・スレ主本人のレスにはポイントが付かないので対象外(付与のルールと同じ)
    ・付与された記録が台帳に無いレスは取り消さない(調べられないときは付与の条件を満たすものだけ取り消す)
    ・スレ主の残高が足りないときは、残高ぶんだけ(ポイントはマイナスにならない。既に使われた分は取り戻せない)
    ・レスごとに冪等キー(thread_reply_revoke:{レスID})を付けるので、BANと削除など複数の経路から呼ばれても二重に引かれない
    戻り値: 取り消したポイント数。"""
    try:
        by_op: dict = {}
        for r in rows:
            op = r.get('op')
            if not op or op == 'STAFF':
                continue
            if r.get('poster') and r['poster'] == op:
                continue
            by_op.setdefault(op, []).append(r)

        revoked = 0
        for op_public_id, items in by_op.items():
            user_res = await execute_query("SELECT id FROM users WHERE public_id = ?", [op_public_id])
            if not user_res:
                continue     # スレ主が会員でない / 既にアカウントが無い
            op_id = user_res[0]['id']
            balance = await points_service.get_balance(op_id)
            for it in items:
                if balance < THREAD_REPLY_POINTS:
                    break
                if await _reply_point_was_awarded(it['reply_id']) is False:
                    continue
                res = await points_service.add_points(
                    op_id, -THREAD_REPLY_POINTS, reason='thread_reply_revoked',
                    description=f"{label}(スレ#{it['thread_id']})のポイント取り消し",
                    source='thread', idempotency_key=f"thread_reply_revoke:{it['reply_id']}",
                )
                if res and res.get('success') and not res.get('duplicate'):
                    balance -= THREAD_REPLY_POINTS
                    revoked += THREAD_REPLY_POINTS
        if revoked:
            print(f"{label}のポイントを取り消しました: {revoked}pt")
        return revoked
    except Exception as e:
        print(f"ポイント取り消しエラー({label}): {e}")
        return 0


def _schedule_revoke_rows(rows: list, label: str):
    """画面への応答を遅らせないよう、ポイントの取り消しはバックグラウンドで行う。"""
    if not rows:
        return
    try:
        asyncio.get_running_loop().create_task(_revoke_reply_bonus_rows(rows, label))
    except RuntimeError:
        pass


async def _revoke_reply_points_for_banned(public_id=None, token=None, dev_token=None) -> int:
    """BANされた人が書いたレス(会員ID / 端末cookie2本。IPでは探さない)に付いていたポイントを取り消す。"""
    conds, params = [], []
    if public_id and public_id != 'STAFF':
        conds.append("r.poster_public_id = ?")
        params.append(public_id)
    if token:
        conds.append("r.visitor_token = ?")
        params.append(token)
    if dev_token:
        conds.append("r.visitor_dev = ?")
        params.append(dev_token)
    if not conds:
        return 0
    rows = await _fetch_reply_bonus_rows(f"({' OR '.join(conds)})", params)
    return await _revoke_reply_bonus_rows(rows, 'BANされた人のレス')


def _schedule_revoke_reply_points(public_id=None, token=None, dev_token=None):
    try:
        asyncio.get_running_loop().create_task(_revoke_reply_points_for_banned(public_id, token, dev_token))
    except RuntimeError:
        pass


async def _delete_images_in_background(urls: list):
    for u in urls:
        try:
            await _delete_r2_key(_r2_key_from_url(u))
        except Exception as e:
            print(f"スレ削除に伴う画像削除エラー: {e}")


async def _remove_thread_with_points(thread_id: int, delete_replies: bool = True):
    """管理者によるスレッド削除。スレ本体とそのレスを全て削除し、次の処理も行う。
      ① そのスレの各レスでスレ主に付いていたポイントを取り消す
      ② レスに添付されていた画像ファイル(R2)も削除する(URLを知っていれば見られる状態を残さない)
      ③ スレを開いている全員の画面に、スレが無くなったことを即時に知らせる
    (スレを消す前にレス・スレ主・画像URLを控えておき、削除後にバックグラウンドで処理する。
     期限切れスレのアーカイブは「削除」ではなく保管なので、この関数は使わない。)"""
    rows = await _fetch_reply_bonus_rows("r.thread_id = ?", [thread_id])
    try:
        image_rows = await execute_query(
            "SELECT image_url FROM replies WHERE thread_id = ? AND image_url IS NOT NULL AND image_url != ''", [thread_id]) or []
    except Exception as e:
        print(f"スレ削除前の画像URL取得エラー: {e}")
        image_rows = []
    if delete_replies:
        await _purge_hidden_in_thread(thread_id)    # 非表示にしてあったレスの原文・画像も消す
    await execute_query("DELETE FROM threads WHERE id = ?", [thread_id])
    if delete_replies:
        await execute_query("DELETE FROM replies WHERE thread_id = ?", [thread_id])
    _HOT_CACHE.pop(thread_id, None)
    _schedule_revoke_rows(rows, '削除されたスレのレス')
    if image_rows and delete_replies:
        try:
            asyncio.get_running_loop().create_task(_delete_images_in_background([r['image_url'] for r in image_rows]))
        except RuntimeError:
            pass
    try:
        await manager.broadcast_thread_event(thread_id, {"type": "thread_reset", "reason": "thread_deleted"})
    except Exception as e:
        print(f"スレ削除の即時配信エラー(thread={thread_id}): {e}")


async def ban_target(public_id, ip, token, reason, dev_token=None, device_hash=None, fp=None):
    """BAN対象に応じて挙動を切り替える。アカウントあり→削除 / 無し→強力BAN。
    BANした人が書いたレスで、スレ主に付いていたポイントは取り消す(_revoke_reply_points_for_banned)。"""
    outcome = 'not_found'
    if public_id and public_id != 'STAFF':
        outcome = await delete_member_account(public_id, reason)
    if outcome == 'protected':
        return outcome
    _schedule_revoke_reply_points(public_id, token, dev_token)
    if outcome == 'not_found':
        # アカウントが元々無い(または既に削除済み) → 強力BAN
        await apply_strong_ban(ip, token, reason, dev_token, device_hash, fp)
    elif BAN_MEMBER_ALSO_BANS_IP and ip:
        await apply_strong_ban(ip, None, reason)
    return outcome


@app.post('/ban_user/{thread_id}/{reply_id}')
async def ban_user(request: Request, thread_id: int, reply_id: int):
    if not can_manage_board(request):
        return text_resp("権限がありません", 403)
    try:
        reply_res = await execute_query(
            "SELECT ip_address, poster_public_id, visitor_token, visitor_dev, device_hash, fp FROM replies WHERE id = ?", [reply_id]
        )
        if reply_res:
            r = reply_res[0]
            outcome = await ban_target(
                r.get('poster_public_id'), r.get('ip_address'), r.get('visitor_token'), f'reply_id={reply_id}',
                r.get('visitor_dev'), r.get('device_hash'), r.get('fp')
            )
            if outcome == 'protected':
                return text_resp("スタッフアカウントはBAN(削除)できません。", 403)
            await _abone_reply(reply_id, ADMIN_BANNED_TEXT)
        referer = request.headers.get('referer') or '/'
        return RedirectResponse(url=referer, status_code=303)
    except Exception as e:
        print(f"BANエラー: {e}")
        return text_resp(f"エラーが発生しました: {e}", 500)


async def _shadow_target_keys(reply_id):
    rows = await execute_query(
        "SELECT poster_public_id, visitor_token, visitor_dev, role, user_id FROM replies WHERE id = ?", [reply_id])
    if not rows:
        return None, []
    r = rows[0]
    if r.get('role') or r.get('user_id') == 'STAFF':
        return 'protected', []
    return 'ok', _shadow_keys(r.get('visitor_token'), r.get('visitor_dev'), r.get('poster_public_id'))


@app.post('/shadow_ban/{thread_id}/{reply_id}')
async def shadow_ban_user(request: Request, thread_id: int, reply_id: int):
    if not can_manage_board(request):
        return text_resp("権限がありません", 403)
    status, keys = await _shadow_target_keys(reply_id)
    if status == 'protected':
        return text_resp("スタッフはサイレントBANできません。", 403)
    if keys:
        await _shadow_add(keys, f'reply_id={reply_id}', cascade=True)
    return RedirectResponse(url=request.headers.get('referer') or '/', status_code=303)


@app.post('/shadow_unban/{thread_id}/{reply_id}')
async def shadow_unban_user(request: Request, thread_id: int, reply_id: int):
    if not can_manage_board(request):
        return text_resp("権限がありません", 403)
    _, keys = await _shadow_target_keys(reply_id)
    for k in keys:
        await execute_query("DELETE FROM shadow_bans WHERE shadow_key = ?", [k])
    # この書き込みでの手動BANから連鎖した分も一緒に解除する
    await execute_query("DELETE FROM shadow_bans WHERE reason = ?", [f'cascade:reply_id={reply_id}'])
    _SHADOW_CACHE.clear()
    return RedirectResponse(url=request.headers.get('referer') or '/', status_code=303)


@app.get('/admin/shadow_bans')
async def admin_shadow_bans(request: Request):
    """現在有効なサイレントBANの一覧。連鎖・自動・通報で付いたものも、ここから個別に解除できる。"""
    if not can_manage_board(request):
        return error_page("権限がありません。", 403)
    rows = await execute_query(
        "SELECT shadow_key, reason, banned_at, expires_at FROM shadow_bans "
        "WHERE expires_at IS NULL OR expires_at > ? ORDER BY banned_at DESC LIMIT 300",
        [datetime.utcnow().isoformat()]) or []
    trs = []
    for r in rows:
        key = r['shadow_key']
        kind = {'t': 'cookie', 'd': '端末', 'm': '会員'}.get(key[:1], '?')
        shown = key[2:] if key[:1] == 'm' else key[2:10] + '…'
        trs.append(
            "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td>"
            "<td><form method='post' action='/admin/shadow_bans/delete'>"
            "<input type='hidden' name='key' value='%s'><button>解除</button></form></td></tr>" % (
                kind, html.escape(shown), html.escape(r.get('reason') or ''),
                html.escape(_to_jst_string(r.get('banned_at'))),
                html.escape(_to_jst_string(r.get('expires_at')) or '無期限'),
                html.escape(key, quote=True)))
    page = (
        "<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>サイレントBAN一覧</title>"
        "<style>body{font-family:sans-serif;margin:16px}table{border-collapse:collapse}"
        "td,th{border:1px solid #ccc;padding:6px 10px;font-size:13px}button{cursor:pointer}</style>"
        "<h1 style='font-size:18px'>サイレントBAN一覧(日本時間)</h1>"
        "<p style='font-size:13px'>理由が <b>cascade:</b> で始まるものは、同じ端末でつながっていた会員への連鎖BANです。"
        "誤って巻き込んだ場合はここから解除してください。</p>"
        "<table><tr><th>種類</th><th>識別子</th><th>理由</th><th>開始</th><th>期限</th><th></th></tr>%s</table>"
        % ("".join(trs) or "<tr><td colspan='6'>有効なサイレントBANはありません。</td></tr>"))
    return HTMLResponse(page)


@app.post('/admin/shadow_bans/delete')
async def admin_shadow_bans_delete(request: Request):
    if not can_manage_board(request):
        return text_resp("権限がありません", 403)
    form = await request.form()
    key = (form.get('key') or '').strip()
    if key:
        await execute_query("DELETE FROM shadow_bans WHERE shadow_key = ?", [key])
        _SHADOW_CACHE.clear()
    return RedirectResponse(url='/admin/shadow_bans', status_code=303)


async def _ban_thread_owner_core(thread_id: int) -> str:
    """スレ主をBANし、スレの中身を全て「BAN済み」に置き換える。
    戻り値: 'ok' / 'not_found' / 'protected'(スタッフ)。
    /ban_thread_owner と管理ダッシュボード(/api/admin/ban)の共通処理。"""
    thread_res = await execute_query("SELECT ip_address, user_id FROM threads WHERE id = ?", [thread_id])
    if not thread_res:
        return 'not_found'
    owner_ip = thread_res[0].get('ip_address')
    owner_public_id = thread_res[0].get('user_id')
    # スレッド作成には必ずログインが必要なため、通常user_idは会員のpublic_id(スレ主は削除対象)。
    outcome = await ban_target(owner_public_id, owner_ip, None, f'thread_id={thread_id}')
    if outcome == 'protected':
        return 'protected'
    await execute_query("UPDATE threads SET title = ? WHERE id = ?", ['【このスレッドは管理員によってBANされました】', thread_id])
    await _purge_hidden_in_thread(thread_id)
    await execute_query("DELETE FROM replies WHERE thread_id = ?", [thread_id])
    await execute_query(
        """INSERT INTO replies (thread_id, author, content, user_id, is_admin, role, image_url, ip_address) 
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        [thread_id, 'あぼーん', 'このスレッドの作成者はBANされました。', '???', 0, None, '', owner_ip]
    )
    _HOT_CACHE.pop(thread_id, None)
    try:   # スレを開いている全員に「レスが全て入れ替わった」ことを即時に知らせる(画面側は再読み込みすればよい)
        await manager.broadcast_thread_event(thread_id, {"type": "thread_reset", "reason": "owner_banned"})
    except Exception as e:
        print(f"スレ全削除の即時配信エラー(thread={thread_id}): {e}")
    return 'ok'


@app.post('/ban_thread_owner/{thread_id}')
async def ban_thread_owner(request: Request, thread_id: int):
    if not can_manage_board(request):
        return text_resp("権限がありません", 403)
    try:
        outcome = await _ban_thread_owner_core(thread_id)
        if outcome == 'protected':
            return text_resp("スタッフアカウントはBAN(削除)できません。", 403)
        return RedirectResponse(url='/', status_code=303)
    except Exception as e:
        print(f"スレッドオーナーBANエラー: {e}")
        return text_resp(f"エラーが発生しました: {e}", 500)


# =====================================================================
# フォロー / DM / ブロック / 通報
# =====================================================================
# DMは「相互フォローのみ」送信可能。判定は必ずサーバー側で行い、
# フロントのボタン表示だけに頼らない。

DM_MAX_LENGTH = 1000
DM_HISTORY_LIMIT = 200
DM_COOLDOWN_SECONDS = 1
LAST_DM_TIMES: dict[int, float] = {}
DM_MAX_IMAGE_BYTES = 5 * 1024 * 1024   # 送信できる画像の元サイズ上限(サーバー側で1600px・WebPに軽量化して保存)
DM_ALLOWED_IMAGE_EXT = {'.jpg', '.jpeg', '.png', '.webp', '.gif'}
DM_IMAGE_TYPE_TO_EXT = {'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp', 'image/gif': '.gif'}

# 画像の送信枚数の上限(member_idごと。DMとグループの合計。時刻はUTC)
# 1分・1時間は直近の経過時間、1日はUTCの暦日(UTC 0時=日本時間9時にリセット)で数える
DM_IMAGE_LIMIT_PER_MINUTE = 5
DM_IMAGE_LIMIT_PER_HOUR = 30
DM_IMAGE_LIMIT_PER_DAY = 100
DM_IMAGE_LOG_KEEP_DAYS = 2                      # 送信回数の記録を残す日数(日の上限の判定には1日あれば足りる)

DM_IMAGE_PAUSE_KEY = 'admin_dm_image_pause'     # admin_switches のキー(画像アップロードの緊急停止)
DM_IMAGE_PAUSE_ROLES = ['admin']                # 緊急停止を操作できる役職
_DM_IMAGE_PAUSE_CACHE = {'on': False, 't': 0.0}
_DM_IMAGE_PAUSE_CACHE_SECONDS = 3.0

_DM_IMAGE_ERRORS = {
    'gif_too_many_frames': f"GIFは{DM_GIF_MAX_FRAMES}フレームまでです。",
    'gif_too_many_pixels': "GIFのサイズとフレーム数の組み合わせが大きすぎます。小さくするか、フレームを減らしてください。",
    'animation_too_large': "アニメーションGIFのファイルサイズが大きすぎます。",
    'webp_too_large': f"画像を{DM_STORED_WEBP_MAX_BYTES // (1024 * 1024)}MB以下に圧縮できませんでした。小さい画像でお試しください。",
}


async def _dm_image_paused() -> bool:
    """画像アップロードが緊急停止中かどうか。3秒だけ結果を持ち回り、スイッチ操作は同じプロセスなら即反映する。"""
    now = time.time()
    if now - _DM_IMAGE_PAUSE_CACHE['t'] < _DM_IMAGE_PAUSE_CACHE_SECONDS:
        return _DM_IMAGE_PAUSE_CACHE['on']
    rows = await execute_query("SELECT is_on FROM admin_switches WHERE switch_key = ?", [DM_IMAGE_PAUSE_KEY])
    on = bool(rows and rows[0].get('is_on'))
    _DM_IMAGE_PAUSE_CACHE['on'] = on
    _DM_IMAGE_PAUSE_CACHE['t'] = now
    return on


async def _dm_image_set_pause(on: bool, by: str, reason: str = '') -> bool:
    """緊急停止のオン/オフを保存する。失敗したら False(呼び出し側で管理者に知らせる)。"""
    conn = await _get_db_conn()
    async with _db_lock:
        try:
            await conn.execute(
                "INSERT OR REPLACE INTO admin_switches (switch_key, is_on, reason, updated_by, updated_at) "
                "VALUES (?, ?, ?, ?, datetime('now'))",
                [DM_IMAGE_PAUSE_KEY, 1 if on else 0, reason, by]
            )
            await conn.commit()
        except Exception as e:
            try:
                await conn.rollback()
            except Exception:
                pass
            print(f"画像アップロード緊急停止の保存エラー: {e}")
            return False
    _DM_IMAGE_PAUSE_CACHE['on'] = on
    _DM_IMAGE_PAUSE_CACHE['t'] = time.time()
    return True


def _dm_image_wait_seconds(oldest: str | None, window_seconds: int) -> int:
    """記録の中で一番古い送信が窓から外れるまでの秒数(最低1秒)。"""
    try:
        t = datetime.strptime(oldest, '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
        left = window_seconds - (datetime.now(timezone.utc) - t).total_seconds()
        return max(1, min(window_seconds, int(left) + 1))
    except Exception:
        return window_seconds


async def _dm_image_reserve(member_id: int):
    """画像1枚ぶんの送信枠を確保する。(枠ID, エラー文, HTTPステータス) を返す。
    上限の判定と記録の追加を1文のINSERTで行うので、同時に何件来ても上限を超えて通ることはない。
    判定に失敗したときは通さない。"""
    conn = await _get_db_conn()
    async with _db_lock:
        try:
            cur = await conn.execute(
                "INSERT INTO dm_image_uploads (member_id) "
                "SELECT ? WHERE "
                "(SELECT COUNT(*) FROM dm_image_uploads WHERE member_id = ? AND created_at >= datetime('now', '-1 minute')) < ? "
                "AND (SELECT COUNT(*) FROM dm_image_uploads WHERE member_id = ? AND created_at >= datetime('now', '-1 hour')) < ? "
                "AND (SELECT COUNT(*) FROM dm_image_uploads WHERE member_id = ? AND created_at >= date('now')) < ?",
                [member_id,
                 member_id, DM_IMAGE_LIMIT_PER_MINUTE,
                 member_id, DM_IMAGE_LIMIT_PER_HOUR,
                 member_id, DM_IMAGE_LIMIT_PER_DAY]
            )
            inserted = cur.rowcount
            slot_id = cur.lastrowid
            await cur.close()
            if inserted == 1:
                await conn.commit()
                return slot_id, None, 200
            await conn.rollback()
            cur = await conn.execute(
                "SELECT "
                "COALESCE(SUM(created_at >= datetime('now', '-1 minute')), 0) AS c_min, "
                "COALESCE(SUM(created_at >= datetime('now', '-1 hour')), 0) AS c_hour, "
                "COALESCE(SUM(created_at >= date('now')), 0) AS c_day, "
                "MIN(CASE WHEN created_at >= datetime('now', '-1 minute') THEN created_at END) AS o_min, "
                "MIN(CASE WHEN created_at >= datetime('now', '-1 hour') THEN created_at END) AS o_hour "
                "FROM dm_image_uploads WHERE member_id = ? AND created_at >= datetime('now', '-1 day')",
                [member_id]
            )
            row = await cur.fetchone()
            await cur.close()
        except Exception as e:
            try:
                await conn.rollback()
            except Exception:
                pass
            print(f"DM画像の送信枠の確保エラー: {e}")
            return None, "画像の送信を処理できませんでした。時間をおいて再度お試しください。", 500
    if row['c_day'] >= DM_IMAGE_LIMIT_PER_DAY:
        return None, (f"1日に送れる画像は{DM_IMAGE_LIMIT_PER_DAY}枚までです。"
                      "毎日UTCの0時(日本時間の午前9時)にリセットされます。"), 429
    if row['c_hour'] >= DM_IMAGE_LIMIT_PER_HOUR:
        minutes = (_dm_image_wait_seconds(row['o_hour'], 3600) + 59) // 60
        return None, f"1時間に送れる画像は{DM_IMAGE_LIMIT_PER_HOUR}枚までです。{minutes}分ほどしてからお試しください。", 429
    seconds = _dm_image_wait_seconds(row['o_min'], 60)
    return None, f"1分間に送れる画像は{DM_IMAGE_LIMIT_PER_MINUTE}枚までです。{seconds}秒ほど待ってからお試しください。", 429


async def _dm_image_release(slot_id):
    """サーバー側の事情(混雑・保存失敗)で送れなかったときは、確保した枠を返す。"""
    if slot_id:
        await execute_query("DELETE FROM dm_image_uploads WHERE id = ?", [slot_id])


async def _dm_image_log_prune():
    """保存期間を過ぎた送信回数の記録を、小分けにして消す(この新規テーブルだけが対象)。"""
    conn = await _get_db_conn()
    while True:
        async with _db_lock:
            cur = await conn.execute(
                "DELETE FROM dm_image_uploads WHERE id IN ("
                "SELECT id FROM dm_image_uploads WHERE created_at < datetime('now', ?) LIMIT 2000)",
                [f"-{DM_IMAGE_LOG_KEEP_DAYS} days"]
            )
            deleted = cur.rowcount
            await cur.close()
            await conn.commit()
        if deleted < 2000:
            break
        await asyncio.sleep(0.5)


async def _dm_store_image(upload, member_id):
    """DM・グループの添付画像を検証・軽量化して R2 に保存し、(object_key, エラー文, HTTPステータス) を返す。"""
    if await _dm_image_paused():
        return None, "現在、画像の送信を一時停止しています。しばらくしてからお試しください。", 403
    ext = os.path.splitext(upload.filename or '')[1].lower()
    if ext not in DM_ALLOWED_IMAGE_EXT:
        ext = DM_IMAGE_TYPE_TO_EXT.get((getattr(upload, 'content_type', '') or '').lower(), '')
    if not ext:
        return None, "画像は jpg / png / webp / gif のみ送れます。", 400

    slot_id, limit_err, limit_status = await _dm_image_reserve(member_id)
    if limit_err:
        return None, limit_err, limit_status

    max_mb = DM_MAX_IMAGE_BYTES // (1024 * 1024)
    declared = getattr(upload, 'size', None)
    if declared is not None and declared > DM_MAX_IMAGE_BYTES:
        return None, f"画像は{max_mb}MB以下にしてください。", 400
    raw = await upload.read(DM_MAX_IMAGE_BYTES + 1)   # 上限より1バイト多く読めば超過が分かる(全部は読まない)
    if not raw:
        return None, "画像が空です。", 400
    if len(raw) > DM_MAX_IMAGE_BYTES:
        return None, f"画像は{max_mb}MB以下にしてください。", 400
    try:
        processed, new_ext = await security_guard.run_image_job(process_dm_image, raw)
    except security_guard.ImageBusy:
        await _dm_image_release(slot_id)
        return None, "画像の処理が混み合っています。少し待ってからお試しください。", 429
    except ValueError as e:
        return None, _DM_IMAGE_ERRORS.get(str(e), "画像を読み込めませんでした。別の画像でお試しください。"), 400
    key = f"dm/{uuid.uuid4().hex}{new_ext}"
    ctype = {'.webp': 'image/webp', '.png': 'image/png', '.gif': 'image/gif'}.get(new_ext, 'image/jpeg')
    try:
        await run_in_threadpool(
            lambda: s3_client.put_object(Bucket=R2_BUCKET_NAME, Key=key, Body=processed, ContentType=ctype)
        )
    except Exception as e:
        print(f"DM画像のR2保存エラー: {e}")
        await _dm_image_release(slot_id)
        return None, "画像の保存に失敗しました。", 500
    return key, None, 200


def _dm_attach_image(m: dict) -> dict:
    """DB行の image_key を、表示用の image_url(認可付き配信URL)に置き換える。"""
    key = m.pop('image_key', None)
    m['image_url'] = f"/dm/image/{m['id']}" if key else None
    return m


def _dm_reply_out(row: dict) -> dict | None:
    """DM返信先の表示用情報。本文はプレーンテキストに戻して返す。"""
    if not row or not row.get('reply_to_id') or row.get('reply_to_sender_id') is None:
        return None
    return {
        'id': row['reply_to_id'],
        'sender_name': row.get('reply_to_username') or '退会したユーザー',
        'content': html.unescape(str(row.get('reply_to_content') or ''))[:80],
    }


_CACHE_CLEANUP_INTERVAL_SECONDS = 120  # 2分おきに掃除する(512MBでは1時間分の蓄積でも危険なため)
_STALE_ENTRY_MAX_AGE_SECONDS = 3600    # どのクールダウンよりも十分長い猶予（1時間）を持たせて破棄する


def _cap_dict_size(d: dict, max_entries: int):
    """辞書が想定外に肥大化しないよう、エントリ数の上限を強制する。
    上限を超えた分は「最も古い(=挿入順で先頭の)」ものから落とす。
    クールダウン判定は数秒〜数十分で無意味になるため、多少落ちても実害はない。
    8GB環境でもこの上限が最後の安全弁になる。"""
    if len(d) <= max_entries:
        return
    overflow = len(d) - max_entries
    for k in list(d.keys())[:overflow]:
        d.pop(k, None)


def _prune_expired(d: dict, now: float, ttl: float, get_timestamp=None):
    """dのうち、タイムスタンプがttl秒より古いエントリを削除する。
    get_timestampを指定すると、値(dict等)からタイムスタンプを取り出す関数として使う。"""
    if get_timestamp is None:
        stale_keys = [k for k, v in d.items() if now - v > ttl]
    else:
        stale_keys = [k for k, v in d.items() if now - get_timestamp(v) > ttl]
    for k in stale_keys:
        d.pop(k, None)


async def _cleanup_memory_caches_loop():
    """LAST_THREAD_TIMES / LAST_REPLY_TIMES / LAST_REPLY_SIGNATURES / LAST_DM_TIMES /
    _PROXY_CHECK_CACHE は、投稿やアクセスのたびにエントリが増える一方で、
    これまで削除される仕組みが無かった。クールダウン判定に使う情報は本来
    数秒〜数時間で不要になるにもかかわらず、ユニークIPや投稿数に比例して
    プロセスのメモリを際限なく消費し続け、長時間稼働させると
    メモリ上限超過でプロセスが落ちる（＝サーバーが頻繁に落ちる）主要因になっていた。
    このタスクは定期的に古いエントリを削除し、辞書のサイズを有界に保つ。"""
    while True:
        await asyncio.sleep(_CACHE_CLEANUP_INTERVAL_SECONDS)
        try:
            now = time.time()


            _prune_expired(LAST_THREAD_TIMES, now, _STALE_ENTRY_MAX_AGE_SECONDS)
            _prune_expired(LAST_REPLY_TIMES, now, _STALE_ENTRY_MAX_AGE_SECONDS)
            _prune_expired(LAST_REPLY_SIGNATURES, now, _STALE_ENTRY_MAX_AGE_SECONDS)
            _prune_expired(LAST_DM_TIMES, now, _STALE_ENTRY_MAX_AGE_SECONDS)
            _prune_expired(LAST_GROUP_TIMES, now, _STALE_ENTRY_MAX_AGE_SECONDS)
            _prune_expired(LAST_GROUP_CREATE_TIMES, now, _STALE_ENTRY_MAX_AGE_SECONDS)
            # === カジノ追加 ===
            _prune_expired(casino_service.LAST_BET_TIMES, now, _STALE_ENTRY_MAX_AGE_SECONDS)
            # ==================
            # 経過時間による掃除に加え、件数上限でも必ず有界にする
            for _d in (LAST_THREAD_TIMES, LAST_REPLY_TIMES, LAST_REPLY_SIGNATURES,
                       LAST_DM_TIMES, LAST_GROUP_TIMES, LAST_GROUP_CREATE_TIMES,
                       _PROXY_CHECK_CACHE, _BANNED_IP_CACHE, _BANNED_TOKEN_CACHE,
                       _BANNED_VISITOR_CACHE, _BIND_THROTTLE,
                       casino_service.LAST_BET_TIMES):  # === カジノ追加 ===
                _cap_dict_size(_d, 30000)  # 8GB RAMに合わせ、短期キャッシュを少し広げる



            
            _prune_expired(
                _PROXY_CHECK_CACHE, now, _PROXY_CACHE_TTL,
                get_timestamp=lambda v: v["checked_at"]
            )
            _prune_expired(_BANNED_IP_CACHE, now, 300)
            _prune_expired(_BANNED_TOKEN_CACHE, now, 300)
            _prune_expired(_BANNED_VISITOR_CACHE, now, 300)
            _prune_expired(_BIND_THROTTLE, now, 600)
        except Exception as e:
            print(f"メモリキャッシュ掃除エラー: {e}")

REPORT_REASONS = {
    'spam': 'スパム・宣伝',
    'harassment': '嫌がらせ・誹謗中傷',
    'sexual': '性的・わいせつな内容',
    'violence': '暴力的・危険な内容',
    'personal_info': '個人情報の晒し',
    'troll': '荒らし・連投',
    'other': 'その他',
}


async def _user_id_by_public_id(public_id: str):
    """public_id から users.id を引く。存在しなければ None。"""
    if not public_id:
        return None
    res = await execute_query("SELECT id FROM users WHERE public_id = ?", [public_id])
    return res[0]['id'] if res else None


async def _require_member(request: Request):
    """ログイン必須APIの共通チェック。(member_id, エラーレスポンス) を返す。"""
    if not is_member_logged_in(request):
        return None, json_resp({"success": False, "error": "ログインが必要です。"}, 401)
    if await is_banned_request(request, get_client_ip(request)):
        return None, json_resp({"success": False, "error": "この操作は許可されていません。"}, 403)
    return request.session.get('member_id'), None


async def is_following(follower_id: int, followee_id: int) -> bool:
    res = await execute_query(
        "SELECT 1 AS ok FROM follows WHERE follower_id = ? AND followee_id = ? LIMIT 1",
        [follower_id, followee_id]
    )
    return bool(res)


async def is_mutual_follow(user_a: int, user_b: int) -> bool:
    """相互フォローかどうかを1クエリで判定する。"""
    res = await execute_query(
        "SELECT COUNT(*) AS cnt FROM follows "
        "WHERE (follower_id = ? AND followee_id = ?) OR (follower_id = ? AND followee_id = ?)",
        [user_a, user_b, user_b, user_a]
    )
    return bool(res) and res[0]['cnt'] >= 2


async def is_blocked_between(user_a: int, user_b: int) -> bool:
    """どちらか一方でもブロックしていればTrue（双方向に遮断する）。"""
    res = await execute_query(
        "SELECT COUNT(*) AS cnt FROM blocks "
        "WHERE (blocker_id = ? AND blocked_id = ?) OR (blocker_id = ? AND blocked_id = ?)",
        [user_a, user_b, user_b, user_a]
    )
    return bool(res) and res[0]['cnt'] > 0


async def can_dm(sender_id: int, target_id: int) -> tuple[bool, str]:
    """DM送信可否を判定する。(可否, 不可の理由) を返す。"""
    if sender_id == target_id:
        return False, "自分自身にDMを送ることはできません。"
    if await is_blocked_between(sender_id, target_id):
        return False, "この相手とはやり取りできません。"
    if not await is_mutual_follow(sender_id, target_id):
        return False, "DMは相互フォローの相手にのみ送信できます。"
    return True, ""


async def get_follow_counts(user_id: int) -> dict:
    res = await execute_query(
        "SELECT "
        " (SELECT COUNT(*) FROM follows WHERE followee_id = ?) AS followers, "
        " (SELECT COUNT(*) FROM follows WHERE follower_id = ?) AS following",
        [user_id, user_id]
    )
    if not res:
        return {'followers': 0, 'following': 0}
    return {'followers': res[0]['followers'], 'following': res[0]['following']}


async def get_unread_dm_count(request: Request) -> int:
    """未読メッセージ件数(DM + グループの合算)。未ログイン時は0。ヘッダー/サイドバーのバッジ表示に使う。
    DMとグループを一つの「メッセージ」にまとめたため、バッジも合算で出す。"""
    if not is_member_logged_in(request):
        return 0
    member_id = request.session.get('member_id')
    dm_res, group_cnt = await asyncio.gather(
        execute_query(
            "SELECT COUNT(*) AS cnt FROM dm_messages m "
            "JOIN dm_conversations c ON c.id = m.conversation_id "
            "WHERE (c.user_a_id = ? OR c.user_b_id = ?) "
            "  AND m.sender_id != ? AND m.read_at IS NULL",
            [member_id, member_id, member_id]
        ),
        get_unread_group_count(member_id),
        return_exceptions=True,
    )
    total = 0
    if isinstance(dm_res, Exception):
        print(f"未読DM件数の取得エラー: {dm_res}")
    elif dm_res:
        total += dm_res[0]['cnt']
    if isinstance(group_cnt, Exception):
        print(f"未読グループ件数の取得エラー: {group_cnt}")
    else:
        total += group_cnt or 0
    return total


async def _get_or_create_conversation(user_a: int, user_b: int) -> int:
    """2人分の会話IDを返す。無ければ作る。user_a_id < user_b_id で正規化する。"""
    lo, hi = (user_a, user_b) if user_a < user_b else (user_b, user_a)
    res = await execute_query(
        "SELECT id FROM dm_conversations WHERE user_a_id = ? AND user_b_id = ?", [lo, hi]
    )
    if res:
        return res[0]['id']
    await execute_query(
        "INSERT INTO dm_conversations (user_a_id, user_b_id) VALUES (?, ?)", [lo, hi]
    )
    res = await execute_query(
        "SELECT id FROM dm_conversations WHERE user_a_id = ? AND user_b_id = ?", [lo, hi]
    )
    return res[0]['id'] if res else None


# ---------------------------------------------------------------------
# DM用 WebSocket（ユーザー単位で接続。どのページにいても着信を受け取れる）
# ---------------------------------------------------------------------
class DMConnectionManager:
    def __init__(self):
        self.connections: dict[int, list[WebSocket]] = {}

    async def connect(self, user_id: int, websocket: WebSocket):
        await websocket.accept()
        self.connections.setdefault(user_id, []).append(websocket)

    def disconnect(self, user_id: int, websocket: WebSocket):
        conns = self.connections.get(user_id)
        if conns and websocket in conns:
            conns.remove(websocket)
            if not conns:
                del self.connections[user_id]

    async def send_to_user_local(self, user_id: int, payload: dict):
        """同一プロセス内でこのuser_idに接続しているWebSocketにのみ配信する。"""
        conns = list(self.connections.get(user_id, []))
        dead = []
        for ws in conns:
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(user_id, ws)

    async def send_to_user(self, user_id: int, payload: dict):
        """全worker配下の接続に配信する。ConnectionManager.broadcast()と同じ方針。"""
        if redis_client is None:
            await self.send_to_user_local(user_id, payload)
            return
        try:
            await redis_client.publish(REALTIME_CHANNEL, json.dumps({
                "kind": "dm_message", "user_id": user_id, "payload": payload
            }))
        except Exception as e:
            print(f"Redis publish エラー(DM送信): {e}")
            await self.send_to_user_local(user_id, payload)


dm_manager = DMConnectionManager()


_dm_ws_reject = {'nosession': 0, 'banned': 0}


# DM用WebSocketの接続数の上限(uvicornの--limit-concurrencyを外すかわりに、アプリ側で守る)
DM_WS_TOTAL_MAX = 400          # サイト全体(スレッド用WebSocketはflood_guard.WS_TOTALで別に管理)
DM_WS_PER_MEMBER_MAX = 8       # 1人あたり(タブ複数・再接続の取りこぼしを見込んだ余裕)
DM_WS_IDLE_TIMEOUT = 120       # 無通信がこの秒数続いたら切る(クライアントは25秒ごとにpingを送る)
_dm_ws_count = {'total': 0, 'by_member': {}}


def _dm_ws_acquire(member_id) -> bool:
    """接続してよいなら True を返して1本分を数える。await を挟まないので競合しない。"""
    if _dm_ws_count['total'] >= DM_WS_TOTAL_MAX:
        return False
    n = _dm_ws_count['by_member'].get(member_id, 0)
    if n >= DM_WS_PER_MEMBER_MAX:
        return False
    _dm_ws_count['by_member'][member_id] = n + 1
    _dm_ws_count['total'] += 1
    return True


def _dm_ws_release(member_id) -> None:
    n = _dm_ws_count['by_member'].get(member_id, 0)
    if n <= 1:
        _dm_ws_count['by_member'].pop(member_id, None)
    else:
        _dm_ws_count['by_member'][member_id] = n - 1
    if _dm_ws_count['total'] > 0:
        _dm_ws_count['total'] -= 1


@app.websocket('/ws/dm')
async def dm_ws(websocket: WebSocket):
    # SessionMiddlewareはWebSocketにも適用されるため、セッションから本人確認できる。
    member_id = websocket.session.get('member_id')
    reject_reason = None
    if not member_id:
        reject_reason = 'nosession'
    elif await ws_is_banned(websocket):
        reject_reason = 'banned'
    if reject_reason:
        # 拒否の内訳を記録する(uvicornのINFOログを止めても、原因の割合が分かるように)
        _dm_ws_reject[reject_reason] += 1
        _n = _dm_ws_reject['nosession'] + _dm_ws_reject['banned']
        if _n == 1 or _n % 50 == 0:
            print(f"/ws/dm 拒否 累計{_n}件 (セッションなし {_dm_ws_reject['nosession']} / BAN {_dm_ws_reject['banned']})")
        await websocket.close(code=1008)
        return
    # 接続数の上限。超えた分は1013(一時的に混雑)で断る。クライアントは間隔を空けて自動再接続する。
    if not _dm_ws_acquire(member_id):
        await websocket.close(code=1013)
        return
    try:
        await dm_manager.connect(member_id, websocket)
        while True:
            # 無通信が続く接続は切る(スリープ等で切断に気づけないまま溜まる接続を防ぐ)
            msg = await asyncio.wait_for(websocket.receive_text(), timeout=DM_WS_IDLE_TIMEOUT)
            if msg == 'ping':
                await websocket.send_text('{"type":"pong"}')
    except asyncio.TimeoutError:
        try:
            await websocket.close()
        except Exception:
            pass
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        dm_manager.disconnect(member_id, websocket)   # 二重に呼んでも安全(未登録なら何もしない)
        _dm_ws_release(member_id)


# ---------------------------------------------------------------------
# フォロー
# ---------------------------------------------------------------------
@app.post('/api/follow/{public_id}')
async def api_follow_toggle(request: Request, public_id: str):
    member_id, err = await _require_member(request)
    if err:
        return err

    target_id = await _user_id_by_public_id(public_id)
    if not target_id:
        return json_resp({"success": False, "error": "ユーザーが見つかりません。"}, 404)
    if target_id == member_id:
        return json_resp({"success": False, "error": "自分自身はフォローできません。"}, 400)
    if await is_blocked_between(member_id, target_id):
        return json_resp({"success": False, "error": "この相手はフォローできません。"}, 403)

    try:
        if await is_following(member_id, target_id):
            await execute_query(
                "DELETE FROM follows WHERE follower_id = ? AND followee_id = ?",
                [member_id, target_id]
            )
            following = False
        else:
            await execute_query(
                "INSERT INTO follows (follower_id, followee_id) VALUES (?, ?)",
                [member_id, target_id]
            )
            following = True
    except Exception as e:
        print(f"フォロー処理エラー: {e}")
        return json_resp({"success": False, "error": "処理に失敗しました。"}, 500)

    counts = await get_follow_counts(target_id)
    return json_resp({
        "success": True,
        "following": following,
        "mutual": await is_mutual_follow(member_id, target_id),
        "followers_count": counts['followers'],
    })


async def _render_follow_list(request: Request, public_id: str, mode: str):
    """mode: 'followers' or 'following'"""
    target = await execute_query(
        "SELECT id, username, public_id FROM users WHERE public_id = ?", [public_id]
    )
    if not target:
        return text_resp("そのユーザーは見つかりませんでした。", 404)
    target = target[0]

    if mode == 'followers':
        sql = (
            "SELECT u.username, u.public_id, u.icon_path, u.bio "
            "FROM follows f JOIN users u ON u.id = f.follower_id "
            "WHERE f.followee_id = ? ORDER BY f.id DESC LIMIT 200"
        )
    else:
        sql = (
            "SELECT u.username, u.public_id, u.icon_path, u.bio "
            "FROM follows f JOIN users u ON u.id = f.followee_id "
            "WHERE f.follower_id = ? ORDER BY f.id DESC LIMIT 200"
        )
    users = await execute_query(sql, [target['id']]) or []

    return templates.TemplateResponse(request, 'follow_list.html', {
        'profile_user': target,
        'mode': mode,
        'users': users,
        'counts': await get_follow_counts(target['id']),
        'unread_dm_count': await get_unread_dm_count(request),
    })


@app.get('/profile/{public_id}/followers')
async def followers_page(request: Request, public_id: str):
    return await _render_follow_list(request, public_id, 'followers')


@app.get('/profile/{public_id}/following')
async def following_page(request: Request, public_id: str):
    return await _render_follow_list(request, public_id, 'following')


# ---------------------------------------------------------------------
# ブロック
# ---------------------------------------------------------------------
@app.post('/api/block/{public_id}')
async def api_block_toggle(request: Request, public_id: str):
    member_id, err = await _require_member(request)
    if err:
        return err

    target_id = await _user_id_by_public_id(public_id)
    if not target_id:
        return json_resp({"success": False, "error": "ユーザーが見つかりません。"}, 404)
    if target_id == member_id:
        return json_resp({"success": False, "error": "自分自身はブロックできません。"}, 400)

    try:
        existing = await execute_query(
            "SELECT 1 AS ok FROM blocks WHERE blocker_id = ? AND blocked_id = ? LIMIT 1",
            [member_id, target_id]
        )
        if existing:
            await execute_query(
                "DELETE FROM blocks WHERE blocker_id = ? AND blocked_id = ?",
                [member_id, target_id]
            )
            blocked = False
        else:
            await execute_query(
                "INSERT INTO blocks (blocker_id, blocked_id) VALUES (?, ?)",
                [member_id, target_id]
            )
            # ブロックしたら双方のフォロー関係も解除する（相互フォロー＝DM可のため）
            await execute_query(
                "DELETE FROM follows WHERE (follower_id = ? AND followee_id = ?) "
                "OR (follower_id = ? AND followee_id = ?)",
                [member_id, target_id, target_id, member_id]
            )
            blocked = True
    except Exception as e:
        print(f"ブロック処理エラー: {e}")
        return json_resp({"success": False, "error": "処理に失敗しました。"}, 500)

    return json_resp({"success": True, "blocked": blocked})


# ---------------------------------------------------------------------
# DM
# ---------------------------------------------------------------------
async def _build_chat_items(member_id: int) -> list:
    """DMとグループを同じ形に揃え、最終メッセージ順に並べた一覧を返す(サイドバー用)。"""
    conversations, groups = await asyncio.gather(
        execute_query(
            "SELECT c.id AS conversation_id, "
            "       u.username, u.public_id, u.icon_path, "
            "       c.last_message_at, "
            "       (SELECT COALESCE(NULLIF(m.content, ''), CASE WHEN m.image_key IS NOT NULL THEN '[画像]' END) "
            "          FROM dm_messages m WHERE m.conversation_id = c.id "
            "          ORDER BY m.id DESC LIMIT 1) AS last_content, "
            "       (SELECT COUNT(*) FROM dm_messages m2 WHERE m2.conversation_id = c.id "
            "          AND m2.sender_id != ? AND m2.read_at IS NULL) AS unread_count "
            "FROM dm_conversations c "
            "JOIN users u ON u.id = CASE WHEN c.user_a_id = ? THEN c.user_b_id ELSE c.user_a_id END "
            "WHERE (c.user_a_id = ? OR c.user_b_id = ?) AND c.last_message_at IS NOT NULL "
            "ORDER BY c.last_message_at DESC LIMIT 100",
            [member_id, member_id, member_id, member_id]
        ),
        execute_query(
            "SELECT g.id, g.name, g.icon_path, g.last_message_at, "
            "  COALESCE(g.last_message_at, g.created_at) AS sort_at, "
            "  (SELECT COUNT(*) FROM group_members x WHERE x.group_id = g.id) AS member_count, "
            "  (SELECT COALESCE(NULLIF(gm.content, ''), CASE WHEN gm.image_key IS NOT NULL THEN '[画像]' END) "
            "     FROM group_messages gm WHERE gm.group_id = g.id AND gm.id > m.join_after_id "
            "     ORDER BY gm.id DESC LIMIT 1) AS last_content, "
            "  (SELECT COUNT(*) FROM group_messages gm2 WHERE gm2.group_id = g.id "
            "     AND gm2.id > m.last_read_id AND gm2.id > m.join_after_id AND gm2.sender_id != ?) AS unread_count "
            "FROM group_members m JOIN group_chats g ON g.id = m.group_id "
            "WHERE m.user_id = ? "
            "ORDER BY COALESCE(g.last_message_at, g.created_at) DESC LIMIT 100",
            [member_id, member_id]
        ),
    )
    items = []
    for c in (conversations or []):
        # 本文は保存時にescape済み。Jinja/JSの自動エスケープと二重にならないよう戻して短縮する
        text = html.unescape(str(c.get('last_content') or ''))
        items.append({
            'kind': 'dm',
            'key': f"dm:{c['public_id']}",
            'id': c['public_id'],
            'name': c['username'],
            'icon_path': c.get('icon_path'),
            'preview': text[:40] + ('…' if len(text) > 40 else ''),
            'time': _to_jst_string(c.get('last_message_at'))[5:16],
            'unread_count': c.get('unread_count') or 0,
            'member_count': None,
            'sort_at': str(c.get('last_message_at') or ''),
        })
    for g in (groups or []):
        text = html.unescape(str(g.get('last_content') or ''))
        items.append({
            'kind': 'group',
            'key': f"group:{g['id']}",
            'id': g['id'],
            'name': g['name'],
            'icon_path': g.get('icon_path'),
            'preview': text[:40] + ('…' if len(text) > 40 else ''),
            'time': _to_jst_string(g.get('last_message_at'))[5:16] if g.get('last_message_at') else '',
            'unread_count': g.get('unread_count') or 0,
            'member_count': g.get('member_count') or 0,
            'sort_at': str(g.get('sort_at') or ''),
        })
    items.sort(key=lambda x: x['sort_at'], reverse=True)
    return items[:100]


async def _render_messages_page(request: Request, init_kind=None, init_id=None):
    """DM・グループ・一覧を1枚にまとめたメッセージ画面(Discord風)。
    /messages, /messages/{public_id}, /groups/{id} はどれもこの画面を返し、最初に開く会話だけが違う。"""
    if not is_member_logged_in(request):
        return RedirectResponse(url='/login')
    member_id = request.session.get('member_id')

    items, mutuals, me_res = await asyncio.gather(
        _build_chat_items(member_id),
        execute_query(
            "SELECT u.username, u.public_id, u.icon_path FROM follows f1 "
            "JOIN follows f2 ON f2.follower_id = f1.followee_id AND f2.followee_id = f1.follower_id "
            "JOIN users u ON u.id = f1.followee_id "
            "WHERE f1.follower_id = ? ORDER BY u.username LIMIT 200",
            [member_id]
        ),
        execute_query("SELECT username, public_id, icon_path FROM users WHERE id = ?", [member_id]),
    )
    me = (me_res or [{}])[0]
    return templates.TemplateResponse(request, 'messages.html', {
        'items': items,
        'mutuals': mutuals or [],
        'me': {'username': me.get('username') or '', 'public_id': me.get('public_id'), 'icon_path': me.get('icon_path')},
        'init_kind': init_kind,
        'init_id': init_id,
        'retracted_text': RETRACTED_TEXT,
        'report_reasons': REPORT_REASONS,
        'max_members': GROUP_MAX_MEMBERS,
        'name_max': GROUP_NAME_MAX,
    })


@app.get('/messages')
async def dm_list(request: Request):
    return await _render_messages_page(request)


@app.get('/messages/{public_id}')
async def dm_conversation(request: Request, public_id: str):
    return await _render_messages_page(request, 'dm', public_id)


@app.get('/api/chat/list')
async def api_chat_list(request: Request):
    """サイドバーの一覧(新着で並び替え・未読数の更新用)。"""
    member_id, err = await _require_member(request)
    if err:
        return err
    return json_resp({"success": True, "items": await _build_chat_items(member_id)})


@app.get('/api/chat/dm/{public_id}')
async def api_chat_dm(request: Request, public_id: str):
    """DM会話を開いたときの初期データ(相手情報・履歴)。開いた = 既読にする。"""
    member_id, err = await _require_member(request)
    if err:
        return err
    partner_res = await execute_query(
        "SELECT id, username, public_id, icon_path FROM users WHERE public_id = ?", [public_id]
    )
    if not partner_res:
        return json_resp({"success": False, "error": "そのユーザーは見つかりませんでした。"}, 404)
    partner = partner_res[0]

    (allowed, reason), conv_res = await asyncio.gather(
        can_dm(member_id, partner['id']),
        execute_query(
            "SELECT id FROM dm_conversations WHERE (user_a_id = ? AND user_b_id = ?) "
            "OR (user_a_id = ? AND user_b_id = ?)",
            [member_id, partner['id'], partner['id'], member_id]
        ),
    )
    conversation_id = conv_res[0]['id'] if conv_res else None
    messages = []
    if conversation_id:
        raw = await execute_query(
            "SELECT m.id, m.sender_id, m.content, m.created_at, m.image_key, m.reply_to_id, "
            "rm.content AS reply_to_content, rm.sender_id AS reply_to_sender_id, "
            "ru.username AS reply_to_username "
            "FROM dm_messages m "
            "LEFT JOIN dm_messages rm ON rm.id = m.reply_to_id AND rm.conversation_id = m.conversation_id "
            "LEFT JOIN users ru ON ru.id = rm.sender_id "
            "WHERE m.conversation_id = ? ORDER BY m.id DESC LIMIT ?",
            [conversation_id, DM_HISTORY_LIMIT]
        ) or []
        for m in reversed(raw):
            messages.append({
                'id': m['id'],
                'content': str(m.get('content') or ''),   # escape済み。URLのリンク化はクライアントで行う
                'image_url': f"/dm/image/{m['id']}" if m.get('image_key') else None,
                'created_at': _to_jst_string(m.get('created_at')),
                'is_mine': m['sender_id'] == member_id,
                'reply_to': _dm_reply_out(m),
            })
        asyncio.create_task(execute_query(
            "UPDATE dm_messages SET read_at = datetime('now') "
            "WHERE conversation_id = ? AND sender_id != ? AND read_at IS NULL",
            [conversation_id, member_id]
        ))
    return json_resp({
        "success": True,
        "conversation_id": conversation_id,
        "partner": {"username": partner['username'], "public_id": partner['public_id'], "icon_path": partner.get('icon_path')},
        "can_send": bool(allowed),
        "deny_reason": reason if not allowed else "",
        "messages": messages,
    })


@app.get('/api/chat/group/{group_id}')
async def api_chat_group(request: Request, group_id: int):
    """グループを開いたときの初期データ(グループ情報・メンバー・履歴)。開いた = 既読にする。"""
    member_id, err = await _require_member(request)
    if err:
        return err
    membership = await _get_group_membership(group_id, member_id)
    if not membership:
        return json_resp({"success": False, "removed": True,
                          "error": "グループが見つからないか、参加していません。"}, 404)
    is_owner = membership['owner_id'] == member_id

    raw, members, addable = await asyncio.gather(
        execute_query(
            _GROUP_MSG_SELECT +
            "WHERE gm.group_id = ? AND gm.id > ? ORDER BY gm.id DESC LIMIT ?",
            [group_id, membership['join_after_id'], GROUP_HISTORY_LIMIT]
        ),
        _group_members(group_id),
        execute_query(
            _MUTUALS_SQL.format(
                extra="AND u.id NOT IN (SELECT user_id FROM group_members WHERE group_id = ?)"
            ),
            [member_id, group_id]
        ) if is_owner else asyncio.sleep(0, result=[]),
    )
    raw = list(reversed(raw or []))
    messages = [_group_msg_out(r, member_id) for r in raw]

    if raw and raw[-1]['id'] > membership['last_read_id']:
        asyncio.create_task(execute_query(
            "UPDATE group_members SET last_read_id = ? WHERE group_id = ? AND user_id = ?",
            [raw[-1]['id'], group_id, member_id]
        ))
    return json_resp({
        "success": True,
        "group": {"id": membership['id'], "name": membership['name'], "owner_id": membership['owner_id'],
                  "icon_path": membership.get('icon_path')},
        "is_owner": is_owner,
        "members": [{"id": u['id'], "username": u['username'], "public_id": u['public_id'],
                     "icon_path": u.get('icon_path')} for u in members],
        "addable": [{"username": u['username'], "public_id": u['public_id'],
                     "icon_path": u.get('icon_path')} for u in (addable or [])],
        "messages": messages,
    })


def _to_jst_string(value):
    """DBのUTC文字列を日本時間の表示用文字列に変換する。失敗時は元の値を返す。"""
    if not value:
        return ''
    try:
        dt_utc = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return (dt_utc + timedelta(hours=9)).strftime('%Y-%m-%d %H:%M')
    except Exception:
        return str(value)


@app.post('/api/dm/{public_id}/send')
async def api_dm_send(request: Request, public_id: str):
    member_id, err = await _require_member(request)
    if err:
        return err

    upload = None
    reply_raw = None
    if 'multipart/form-data' in (request.headers.get('content-type') or '').lower():
        form = await request.form()
        content = (form.get('content') or '').strip()
        up = form.get('image')
        if up is not None and getattr(up, 'filename', ''):
            upload = up
        reply_raw = form.get('reply_to_id')
    else:
        body = await get_json_silent(request) or {}
        content = (body.get('content') or '').strip()
        reply_raw = body.get('reply_to_id')

    reply_to_id = None
    if reply_raw not in (None, ''):
        try:
            reply_to_id = int(reply_raw)
            if reply_to_id <= 0:
                raise ValueError
        except (TypeError, ValueError):
            return json_resp({"success": False, "error": "返信先の指定が正しくありません。"}, 400)

    if not content and upload is None:
        return json_resp({"success": False, "error": "本文が空です。"}, 400)
    if len(content) > DM_MAX_LENGTH:
        return json_resp({"success": False, "error": f"本文は{DM_MAX_LENGTH}文字以内にしてください。"}, 400)

    target_id = await _user_id_by_public_id(public_id)
    if not target_id:
        return json_resp({"success": False, "error": "ユーザーが見つかりません。"}, 404)
    allowed, reason = await can_dm(member_id, target_id)
    if not allowed:
        return json_resp({"success": False, "error": reason}, 403)

    conversation_id = await _get_or_create_conversation(member_id, target_id)
    if not conversation_id:
        return json_resp({"success": False, "error": "会話の作成に失敗しました。"}, 500)
    if reply_to_id is not None:
        target_message = await execute_query(
            "SELECT id FROM dm_messages WHERE id = ? AND conversation_id = ?",
            [reply_to_id, conversation_id]
        )
        if not target_message:
            return json_resp({"success": False, "error": "返信先メッセージが見つかりません。"}, 400)

    now = time.time()
    last = LAST_DM_TIMES.get(member_id)
    if last is not None and now - last < DM_COOLDOWN_SECONDS:
        return json_resp({"success": False, "error": "送信が速すぎます。少し待ってください。"}, 429)
    LAST_DM_TIMES[member_id] = now

    safe_content = html.escape(content)
    image_key = None
    if upload is not None:
        image_key, img_err, img_status = await _dm_store_image(upload, member_id)
        if img_err:
            return json_resp({"success": False, "error": img_err}, img_status)

    try:
        await execute_query(
            "INSERT INTO dm_messages (conversation_id, sender_id, content, image_key, reply_to_id) "
            "VALUES (?, ?, ?, ?, ?)",
            [conversation_id, member_id, safe_content, image_key, reply_to_id]
        )
        await execute_query(
            "UPDATE dm_conversations SET last_message_at = datetime('now') WHERE id = ?",
            [conversation_id]
        )
        res = await execute_query(
            "SELECT m.id, m.sender_id, m.content, m.created_at, m.image_key, m.reply_to_id, "
            "rm.content AS reply_to_content, rm.sender_id AS reply_to_sender_id, "
            "ru.username AS reply_to_username "
            "FROM dm_messages m "
            "LEFT JOIN dm_messages rm ON rm.id = m.reply_to_id AND rm.conversation_id = m.conversation_id "
            "LEFT JOIN users ru ON ru.id = rm.sender_id "
            "WHERE m.conversation_id = ? ORDER BY m.id DESC LIMIT 1",
            [conversation_id]
        )
        if not res:
            return json_resp({"success": False, "error": "送信に失敗しました。"}, 500)
        new_message = dict(res[0])
        new_message['reply_to'] = _dm_reply_out(new_message)
        _dm_attach_image(new_message)
    except Exception as e:
        print(f"DM送信エラー: {e}")
        return json_resp({"success": False, "error": "送信に失敗しました。"}, 500)

    new_message['created_at'] = _to_jst_string(new_message.get('created_at'))
    sender_public_id = await get_member_public_id(request)
    await dm_manager.send_to_user(target_id, {
        "type": "dm_new",
        "conversation_id": conversation_id,
        "from_public_id": sender_public_id,
        "from_username": request.session.get('member_username'),
        "message": {**new_message, "is_mine": False},
    })
    await dm_manager.send_to_user(member_id, {
        "type": "dm_sent",
        "conversation_id": conversation_id,
        "to_public_id": public_id,
        "message": {**new_message, "is_mine": True},
    })
    return json_resp({"success": True, "message": {**new_message, "is_mine": True}})


@app.post('/api/dm/message/{message_id}/retract')
async def api_dm_retract(request: Request, message_id: int):
    """自分が送ったDMを送信取り消しする。本文は「内容を送信取り消しされました。」になり、
    添付画像は消える。相手の画面にも反映される。"""
    member_id, err = await _require_member(request)
    if err:
        return err
    rows = await execute_query(
        "SELECT m.id, m.sender_id, m.content, m.image_key, m.conversation_id, "
        "       c.user_a_id, c.user_b_id "
        "FROM dm_messages m JOIN dm_conversations c ON c.id = m.conversation_id WHERE m.id = ?",
        [message_id]
    )
    if not rows:
        return json_resp({"success": False, "error": "メッセージが見つかりません。"}, 404)
    m = rows[0]
    if m['sender_id'] != member_id:
        return json_resp({"success": False, "error": "自分が送ったメッセージだけ取り消せます。"}, 403)
    if (m.get('content') or '') == RETRACTED_TEXT and not m.get('image_key'):
        return json_resp({"success": False, "error": "すでに取り消されています。"}, 400)

    try:
        await execute_query(
            "UPDATE dm_messages SET content = ?, image_key = NULL WHERE id = ? AND sender_id = ?",
            [RETRACTED_TEXT, message_id, member_id]
        )
    except Exception as e:
        print(f"DM取り消しエラー: {e}")
        return json_resp({"success": False, "error": "取り消しに失敗しました。"}, 500)

    await _delete_r2_key(m.get('image_key'))
    other_id = m['user_b_id'] if m['user_a_id'] == member_id else m['user_a_id']
    event = {"type": "dm_retracted", "message_id": message_id,
             "conversation_id": m['conversation_id'], "text": RETRACTED_TEXT}
    await dm_manager.send_to_user(other_id, event)
    await dm_manager.send_to_user(member_id, event)
    return {"success": True, "text": RETRACTED_TEXT}


@app.get('/api/dm/{public_id}/poll')
async def api_dm_poll(request: Request, public_id: str):
    """
    WebSocketでのリアルタイム配信が届かない環境(複数インスタンス構成や、
    WebSocketがブロックされるホスティング環境など)でも新着メッセージを
    取り逃さないための保険。指定したメッセージID以降の新着だけを返す。
    フロント側は数秒おきにこれを叩き、WebSocketの受信と重複しないよう
    メッセージIDで重複排除する。
    """
    member_id, err = await _require_member(request)
    if err:
        return err

    after_id_raw = request.query_params.get('after_id')
    try:
        after_id = int(after_id_raw) if after_id_raw is not None else 0
    except (TypeError, ValueError):
        after_id = 0

    target_id = await _user_id_by_public_id(public_id)
    if not target_id:
        return json_resp({"success": False, "error": "ユーザーが見つかりません。"}, 404)

    conv_res = await execute_query(
        "SELECT id FROM dm_conversations WHERE (user_a_id = ? AND user_b_id = ?) "
        "OR (user_a_id = ? AND user_b_id = ?)",
        [member_id, target_id, target_id, member_id]
    )
    if not conv_res:
        return {"success": True, "messages": []}
    conversation_id = conv_res[0]['id']

    try:
        rows = await execute_query(
            "SELECT m.id, m.sender_id, m.content, m.created_at, m.image_key, m.reply_to_id, "
            "rm.content AS reply_to_content, rm.sender_id AS reply_to_sender_id, "
            "ru.username AS reply_to_username "
            "FROM dm_messages m "
            "LEFT JOIN dm_messages rm ON rm.id = m.reply_to_id AND rm.conversation_id = m.conversation_id "
            "LEFT JOIN users ru ON ru.id = rm.sender_id "
            "WHERE m.conversation_id = ? AND m.id > ? ORDER BY m.id ASC LIMIT 50",
            [conversation_id, after_id]
        ) or []

        if rows:
            # ポーリングで取得した = 開いて見ているとみなし、相手からの分は既読にする
            await execute_query(
                "UPDATE dm_messages SET read_at = datetime('now') "
                "WHERE conversation_id = ? AND sender_id != ? AND read_at IS NULL",
                [conversation_id, member_id]
            )

        messages = []
        for r in rows:
            content = str(r.get('content') or '')
            content = re.sub(
                r'(https?://[^\s<>]+)',
                r'<a href="\1" target="_blank" rel="noopener noreferrer nofollow">\1</a>',
                content
            )
            messages.append({
                "id": r['id'],
                "content": content,
                "image_url": f"/dm/image/{r['id']}" if r.get('image_key') else None,
                "created_at": _to_jst_string(r.get('created_at')),
                "is_mine": r['sender_id'] == member_id,
                "reply_to": _dm_reply_out(r),
            })
        retracted = await execute_query(
            "SELECT id FROM dm_messages WHERE conversation_id = ? AND content = ? "
            "ORDER BY id DESC LIMIT 100",
            [conversation_id, RETRACTED_TEXT]
        ) or []
        return {"success": True, "messages": messages,
                "retracted_ids": [x['id'] for x in retracted], "retracted_text": RETRACTED_TEXT}
    except Exception as e:
        print(f"DMポーリングエラー: {e}")
        return json_resp({"success": False, "error": "取得に失敗しました。"}, 500)


# ---------------------------------------------------------------------
# ログインボーナス
# ---------------------------------------------------------------------
# 1日1回(日本時間の日付で切り替え)、ログイン中の会員がサイトを開いたときに付与する。
# 連続日数も数え、「連続ログインが◯日に達した日」に追加ボーナスが付く(達成日ごとに金額が違う)。
LOGIN_BONUS_POINTS = 10             # 毎日のボーナス
LOGIN_BONUS_MILESTONES = {          # {連続日数: 追加ポイント}  ← ここを書き換えれば調整できる
    7: 10,
    14: 20,
    30: 50,
}
# 上の節目をすべて超えたあとは、この周期で追加ボーナスを出し続ける。
# [(周期の日数, 追加ポイント)] ← 上にあるものを優先(30日ごと と 7日ごとが重なる日は30日ごとだけ付く)
LOGIN_BONUS_REPEATING = [
    (30, 50),    # 60日・90日・120日…
    (7, 10),     # 35日・42日・49日…(30日ごとの日と重なるときは上を優先)
]
_JST = timezone(timedelta(hours=9))
_LOGIN_BONUS_CLAIMED: dict[int, str] = {}   # {user_id: 付与済みの日付} DBへの問い合わせを省くキャッシュ


def _login_bonus_extra(streak: int) -> int:
    """連続日数に応じた追加ボーナス。最後の節目(30日)までは表どおり、それ以降は周期で出し続ける。"""
    if streak in LOGIN_BONUS_MILESTONES:
        return LOGIN_BONUS_MILESTONES[streak]
    if streak > max(LOGIN_BONUS_MILESTONES):
        for period, pts in LOGIN_BONUS_REPEATING:
            if streak % period == 0:
                return pts
    return 0


async def _ensure_login_bonus_schema():
    conn = await _get_db_conn()
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS login_bonus_state (
            user_id INTEGER PRIMARY KEY,
            last_date TEXT NOT NULL,
            streak INTEGER NOT NULL DEFAULT 1
        )
    """)
    await conn.commit()


async def claim_daily_login_bonus(user_id: int):
    """その日の初回ならボーナスを付与して詳細を返す。付与済み/失敗なら None。
    二重付与は points_service の冪等キー(daily_login:{user_id}:{日付})が防ぐ。"""
    today_dt = datetime.now(_JST).date()
    today = today_dt.isoformat()
    if _LOGIN_BONUS_CLAIMED.get(user_id) == today:
        return None

    conn = await _get_db_conn()
    async with _db_lock:
        cur = await conn.execute(
            "SELECT last_date, streak FROM login_bonus_state WHERE user_id = ?", [user_id]
        )
        row = await cur.fetchone()
        await cur.close()
    last_date = row[0] if row else None
    prev_streak = int(row[1]) if row else 0

    if last_date == today:
        _LOGIN_BONUS_CLAIMED[user_id] = today
        return None
    streak = prev_streak + 1 if last_date == (today_dt - timedelta(days=1)).isoformat() else 1

    extra = _login_bonus_extra(streak)
    bonus = LOGIN_BONUS_POINTS + extra
    description = f"ログインボーナス（{streak}日連続）" + (f" {streak}日達成ボーナス+{extra}" if extra else "")

    result = await points_service.add_points(
        user_id, bonus, reason='daily_login', description=description,
        source='system', idempotency_key=f"daily_login:{user_id}:{today}",
    )
    if result['duplicate']:
        _LOGIN_BONUS_CLAIMED[user_id] = today
        return None
    if not result['success']:
        return None

    async with _db_lock:
        await conn.execute(
            "INSERT INTO login_bonus_state (user_id, last_date, streak) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET last_date = excluded.last_date, streak = excluded.streak",
            [user_id, today, streak],
        )
        await conn.commit()
    _LOGIN_BONUS_CLAIMED[user_id] = today
    return {'points': bonus, 'extra': extra, 'streak': streak, 'balance': result['balance']}


@app.post('/api/login_bonus/claim')
async def api_login_bonus_claim(request: Request):
    """ページ表示時にフロントから呼ばれる。その日の初回だけ granted=True を返す。"""
    if not is_member_logged_in(request):
        return json_resp({"success": True, "granted": False})
    member_id = request.session.get('member_id')
    try:
        info = await claim_daily_login_bonus(member_id)
    except Exception as e:
        print(f"ログインボーナス付与エラー: {e}")
        return json_resp({"success": True, "granted": False})
    if not info:
        return json_resp({"success": True, "granted": False})
    return json_resp({"success": True, "granted": True, **info})


# ---------------------------------------------------------------------
# 季節ページ /season : アドベントカレンダー + 願いのツリー
#   - 期間(日本時間)だけ開く。期間を過ぎると自動で封鎖され、翌年また期間が来れば自動で復活する。
#   - アドベントカレンダーは、ログインボーナス(claim_daily_login_bonus)とは完全に別の仕組み。
# ---------------------------------------------------------------------
SEASON_OPEN_MD = (12, 1)        # ページを開く日 (月, 日)
SEASON_CLOSE_MD = (12, 26)      # ページを閉じる日(この日いっぱいは開いている)
SEASON_FORCE_DATE = None        # テスト用。'2026-12-05' のように入れるとその日として動く。本番では必ず None
ADVENT_LAST_DAY = 25            # 窓は 1〜25
ADVENT_ALLOW_PAST = True        # True: 今日までの窓を開けられる(未来の窓は不可) / False: 当日の窓だけ
ADVENT_DEFAULT_POINTS = 5       # 窓1つあたりの基本ポイント
ADVENT_POINTS = {7: 10, 14: 10, 21: 10, 24: 30, 25: 50}   # {日: ポイント} ← 特別な日だけ上書き
ADVENT_MESSAGES = {
    1: "12月のはじまり。今日から毎日、小さなプレゼントをどうぞ。",
    2: "あったかい飲み物がおいしい季節ですね。",
    3: "ツリーに願い事のカードをかけてみませんか？",
    4: "イルミネーションを見に行きたくなる頃です。",
    5: "雪の予報、チェックしましたか？",
    6: "サンタさんはもうプレゼントを準備中かも。",
    7: "1週間達成！ちょっとだけ豪華なプレゼントです。",
    8: "手袋とマフラーの出番ですね。",
    9: "クリスマスソング、そろそろ解禁でしょうか。",
    10: "折り返しまであと少し。",
    11: "ケーキはどれにするか決めましたか？",
    12: "今日の窓は、ほかほかのみかんです。",
    13: "13日の金曜日じゃなくても、いいことありますように。",
    14: "2週間達成！ちょっとだけ豪華なプレゼントです。",
    15: "年末までもうひと踏ん張り。",
    16: "部屋の飾りつけ、できましたか？",
    17: "トナカイたちはウォーミングアップ中。",
    18: "「今年いちばんうれしかったこと」は何でしたか？",
    19: "クリスマスまで、あと一週間もありません。",
    20: "プレゼントは何にしよう…と考える時間も楽しいですよね。",
    21: "3週間達成！ちょっとだけ豪華なプレゼントです。",
    22: "冬至。ゆず湯であったまりましょう。",
    23: "明日はクリスマス・イブ。もうすぐです！",
    24: "メリークリスマス・イブ。特別なプレゼントをどうぞ。",
    25: "メリークリスマス。最後の窓です。いつもありがとう！",
}
WISH_MAX_LENGTH = 40            # 願い事の最大文字数
WISH_POINTS = 3                 # 願い事を初めてかけたときのポイント(その年1回だけ。0で無効)
WISH_TREE_LIMIT = 60            # ツリーに下げるカードの最大枚数(新しい順)
WISH_COOLDOWN_SECONDS = 5
_LAST_WISH_TIMES: dict[int, float] = {}


def _season_today():
    """日本時間の「今日」。SEASON_FORCE_DATE が入っていればその日として扱う(テスト用)。"""
    if SEASON_FORCE_DATE:
        try:
            return datetime.fromisoformat(SEASON_FORCE_DATE).date()
        except ValueError:
            pass
    return datetime.now(_JST).date()


def _season_is_open(today=None) -> bool:
    today = today or _season_today()
    return SEASON_OPEN_MD <= (today.month, today.day) <= SEASON_CLOSE_MD


def _advent_can_open(day: int, today) -> bool:
    if today.month != 12 or not (1 <= day <= ADVENT_LAST_DAY):
        return False
    return day <= today.day if ADVENT_ALLOW_PAST else day == today.day


async def _ensure_season_schema():
    conn = await _get_db_conn()
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS advent_opens (
            user_id INTEGER NOT NULL,
            year INTEGER NOT NULL,
            day INTEGER NOT NULL,
            points INTEGER NOT NULL DEFAULT 0,
            opened_at TEXT NOT NULL,
            PRIMARY KEY (user_id, year, day)
        )
    """)
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS wish_cards (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            year INTEGER NOT NULL,
            text TEXT NOT NULL,
            hidden INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (user_id, year)
        )
    """)
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_wish_cards_year ON wish_cards (year, hidden, id)"
    )
    await conn.commit()


def _season_now_str() -> str:
    return datetime.now(_JST).strftime('%Y-%m-%d %H:%M:%S')


@app.get('/season')
async def season_page(request: Request):
    """クリスマス特設ページ。期間外は封鎖(運営スタッフだけプレビュー可)。"""
    today = _season_today()
    in_season = _season_is_open(today)
    staff = can_manage_board(request)
    closed = (not in_season) and (not staff)
    return templates.TemplateResponse(request, 'season.html', {
        'closed': closed,
        'preview': (not in_season) and staff,
        'year': today.year,
        'logged_in': is_member_logged_in(request),
        'wish_max': WISH_MAX_LENGTH,
        'wish_points': WISH_POINTS,
    }, status_code=404 if closed else 200)


@app.get('/api/season/state')
async def api_season_state(request: Request):
    today = _season_today()
    in_season = _season_is_open(today)
    staff = can_manage_board(request)
    if not in_season and not staff:
        return json_resp({"success": False, "closed": True, "error": "このページは期間限定です。"}, 403)
    year = today.year
    member_id = request.session.get('member_id')
    try:
        opened = {}
        my_wish = None
        if member_id:
            rows = await execute_query(
                "SELECT day, points FROM advent_opens WHERE user_id = ? AND year = ?", [member_id, year]
            ) or []
            opened = {int(r['day']): int(r['points']) for r in rows}
            mine = await execute_query(
                "SELECT text FROM wish_cards WHERE user_id = ? AND year = ?", [member_id, year]
            ) or []
            my_wish = mine[0]['text'] if mine else None

        days = []
        for d in range(1, ADVENT_LAST_DAY + 1):
            if d in opened:
                item = {"day": d, "status": "opened", "points": opened[d], "message": ADVENT_MESSAGES.get(d, "")}
            elif in_season and _advent_can_open(d, today):
                item = {"day": d, "status": "available"}
            else:
                item = {"day": d, "status": "locked"}
            days.append(item)

        rows = await execute_query(
            "SELECT id, user_id, text FROM wish_cards WHERE year = ? AND hidden = 0 ORDER BY id DESC LIMIT ?",
            [year, WISH_TREE_LIMIT],
        ) or []
        total_rows = await execute_query(
            "SELECT COUNT(*) AS c FROM wish_cards WHERE year = ? AND hidden = 0", [year]
        ) or []
        wishes = [{"id": r['id'], "text": r['text'], "mine": bool(member_id) and r['user_id'] == member_id}
                  for r in rows]
        return json_resp({
            "success": True, "year": year, "open": in_season,
            "logged_in": bool(member_id), "can_moderate": bool(staff),
            "advent": {"days": days, "today_day": today.day if today.month == 12 else 0,
                       "allow_past": ADVENT_ALLOW_PAST},
            "wishes": wishes, "wish_total": int(total_rows[0]['c']) if total_rows else len(wishes),
            "my_wish": my_wish, "wish_max": WISH_MAX_LENGTH, "wish_points": WISH_POINTS,
        })
    except Exception as e:
        print(f"季節ページ状態取得エラー: {e}")
        return json_resp({"success": False, "error": "読み込みに失敗しました。"}, 500)


@app.post('/api/season/advent/open')
async def api_season_advent_open(request: Request):
    member_id, err = await _require_member(request)
    if err:
        return err
    today = _season_today()
    if not _season_is_open(today):
        return json_resp({"success": False, "error": "このページは期間限定です。"}, 403)
    body = await get_json_silent(request) or {}
    try:
        day = int(body.get('day'))
    except (TypeError, ValueError):
        return json_resp({"success": False, "error": "窓の指定が正しくありません。"}, 400)
    if not _advent_can_open(day, today):
        return json_resp({"success": False, "error": "この窓はまだ開けられません。"}, 400)
    year = today.year
    try:
        done = await execute_query(
            "SELECT points FROM advent_opens WHERE user_id = ? AND year = ? AND day = ?",
            [member_id, year, day],
        ) or []
        if done:
            return json_resp({"success": True, "already": True, "day": day,
                              "points": int(done[0]['points']), "message": ADVENT_MESSAGES.get(day, "")})
        pts = ADVENT_POINTS.get(day, ADVENT_DEFAULT_POINTS)
        # 冪等キーがあるので、連打・再送でもポイントは1回しか付かない
        result = await points_service.add_points(
            member_id, pts, reason='advent_calendar', description=f"アドベントカレンダー（12/{day}）",
            source='system', idempotency_key=f"advent:{member_id}:{year}:{day}",
        )
        if not result.get('success') and not result.get('duplicate'):
            return json_resp({"success": False, "error": "ポイントの付与に失敗しました。"}, 500)
        await execute_query(
            "INSERT OR IGNORE INTO advent_opens (user_id, year, day, points, opened_at) VALUES (?, ?, ?, ?, ?)",
            [member_id, year, day, pts, _season_now_str()],
        )
        return json_resp({"success": True, "already": bool(result.get('duplicate')), "day": day,
                          "points": pts, "message": ADVENT_MESSAGES.get(day, ""),
                          "balance": result.get('balance')})
    except Exception as e:
        print(f"アドベントカレンダーエラー: {e}")
        return json_resp({"success": False, "error": "開けられませんでした。もう一度お試しください。"}, 500)


_WISH_URL_RE = re.compile(r'https?:|www\.|[a-z0-9-]+\.(com|net|jp|org|info|xyz|io|me)\b', re.IGNORECASE)


@app.post('/api/season/wish')
async def api_season_wish_post(request: Request):
    """願い事をツリーにかける(1人1枚。期間中は書き直せる)。"""
    member_id, err = await _require_member(request)
    if err:
        return err
    today = _season_today()
    if not _season_is_open(today):
        return json_resp({"success": False, "error": "このページは期間限定です。"}, 403)
    body = await get_json_silent(request) or {}
    text = re.sub(r'\s+', ' ', str(body.get('text') or '')).strip()
    if not text:
        return json_resp({"success": False, "error": "願い事を書いてください。"}, 400)
    if len(text) > WISH_MAX_LENGTH:
        return json_resp({"success": False, "error": f"願い事は{WISH_MAX_LENGTH}文字までです。"}, 400)
    if _WISH_URL_RE.search(text):
        return json_resp({"success": False, "error": "URLは入れられません。"}, 400)
    now = time.time()
    last = _LAST_WISH_TIMES.get(member_id)
    if last is not None and now - last < WISH_COOLDOWN_SECONDS:
        return json_resp({"success": False, "error": "操作が速すぎます。少し待ってください。"}, 429)
    _LAST_WISH_TIMES[member_id] = now
    text = filter_ng_words(text)
    year = today.year
    try:
        had = await execute_query(
            "SELECT id FROM wish_cards WHERE user_id = ? AND year = ?", [member_id, year]
        ) or []
        ts = _season_now_str()
        await execute_query(
            "INSERT INTO wish_cards (user_id, year, text, hidden, created_at, updated_at) VALUES (?, ?, ?, 0, ?, ?) "
            "ON CONFLICT(user_id, year) DO UPDATE SET text = excluded.text, updated_at = excluded.updated_at",
            [member_id, year, text, ts, ts],
        )
        points = 0
        if WISH_POINTS > 0 and not had:
            res = await points_service.add_points(
                member_id, WISH_POINTS, reason='wish_card', description="願いのツリーに願い事をかけた",
                source='system', idempotency_key=f"wish_card:{member_id}:{year}",
            )
            if res.get('success') and not res.get('duplicate'):
                points = WISH_POINTS
        return json_resp({"success": True, "text": text, "updated": bool(had), "points": points})
    except Exception as e:
        print(f"願い事の保存エラー: {e}")
        return json_resp({"success": False, "error": "保存できませんでした。もう一度お試しください。"}, 500)


@app.delete('/api/season/wish')
async def api_season_wish_delete(request: Request):
    """自分の願い事を取り下げる。"""
    member_id, err = await _require_member(request)
    if err:
        return err
    today = _season_today()
    if not _season_is_open(today):
        return json_resp({"success": False, "error": "このページは期間限定です。"}, 403)
    await execute_query("DELETE FROM wish_cards WHERE user_id = ? AND year = ?", [member_id, today.year])
    return json_resp({"success": True})


@app.post('/api/season/wish/{wish_id}/hide')
async def api_season_wish_hide(request: Request, wish_id: int):
    """運営スタッフ用: 不適切な願い事をツリーから外す(DBには残る)。"""
    if not can_manage_board(request):
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    await execute_query("UPDATE wish_cards SET hidden = 1 WHERE id = ?", [wish_id])
    return json_resp({"success": True})


# ---------------------------------------------------------------------
# ポイント送金
# ---------------------------------------------------------------------
POINT_TRANSFER_MIN = 1
POINT_TRANSFER_MAX = 100000               # 1回あたりの上限(必要に応じて調整)
POINT_TRANSFER_COOLDOWN_SECONDS = 3
LAST_POINT_TRANSFER_TIMES: dict[int, float] = {}

POINT_TRANSFER_ERRORS = {
    'insufficient_balance': 'ポイントが足りません。',
    'recipient_not_found': '送金先のユーザーが見つかりません。',
    'same_user': '自分自身には送金できません。',
    'invalid_amount': '金額が正しくありません。',
}


@app.post('/api/points/transfer/{public_id}')
async def api_points_transfer(request: Request, public_id: str):
    member_id, err = await _require_member(request)
    if err:
        return err

    body = await get_json_silent(request) or {}
    try:
        amount = int(body.get('amount'))
    except (TypeError, ValueError):
        return json_resp({"success": False, "error": "金額は整数で入力してください。"}, 400)
    if amount < POINT_TRANSFER_MIN or amount > POINT_TRANSFER_MAX:
        return json_resp({
            "success": False,
            "error": f"送金できるのは1回につき{POINT_TRANSFER_MIN:,}〜{POINT_TRANSFER_MAX:,}ポイントです。",
        }, 400)

    target_id = await _user_id_by_public_id(public_id)
    if not target_id:
        return json_resp({"success": False, "error": "ユーザーが見つかりません。"}, 404)
    if target_id == member_id:
        return json_resp({"success": False, "error": "自分自身には送金できません。"}, 400)
    if await is_blocked_between(member_id, target_id):
        return json_resp({"success": False, "error": "この相手には送金できません。"}, 403)

    now = time.time()
    last = LAST_POINT_TRANSFER_TIMES.get(member_id)
    if last is not None and now - last < POINT_TRANSFER_COOLDOWN_SECONDS:
        return json_resp({"success": False, "error": "操作が速すぎます。少し待ってください。"}, 429)
    LAST_POINT_TRANSFER_TIMES[member_id] = now

    names = await execute_query(
        "SELECT id, username FROM users WHERE id IN (?, ?)", [member_id, target_id]
    ) or []
    name_by_id = {r['id']: r['username'] for r in names}
    from_name = name_by_id.get(member_id) or '不明'
    to_name = name_by_id.get(target_id) or '不明'

    # 画面を開くたびに作られる request_id を冪等キーにして、二重クリック・再送で二重送金しない。
    request_id = str(body.get('request_id') or '')[:64]
    idem_key = f"transfer:{member_id}:{request_id}" if request_id else None

    try:
        result = await points_service.transfer_points(
            member_id, target_id, amount,
            description_out=f"{to_name} さんへ送金",
            description_in=f"{from_name} さんから受け取り",
            source='transfer',
            idempotency_key=idem_key,
        )
    except Exception as e:
        print(f"ポイント送金エラー: {e}")
        return json_resp({"success": False, "error": "送金に失敗しました。"}, 500)

    if result['success']:
        return json_resp({"success": True, "balance": result['balance'], "amount": amount, "to": to_name})
    if result['duplicate']:
        return json_resp({"success": False, "error": "この送金はすでに処理されています。"}, 409)
    return json_resp({
        "success": False,
        "error": POINT_TRANSFER_ERRORS.get(result['error'], '送金に失敗しました。'),
    }, 400)


@app.get('/dm/image/{message_id}')
async def dm_image(request: Request, message_id: int):
    """DMの添付画像を配信する。その会話の当事者(送信者・受信者)だけが見られる。"""
    if not is_member_logged_in(request):
        return error_page("ログインが必要です。", 401)
    member_id = request.session.get('member_id')
    rows = await execute_query(
        "SELECT m.image_key FROM dm_messages m "
        "JOIN dm_conversations c ON c.id = m.conversation_id "
        "WHERE m.id = ? AND m.image_key IS NOT NULL AND (c.user_a_id = ? OR c.user_b_id = ?)",
        [message_id, member_id, member_id]
    )
    if not rows:
        return error_page("画像が見つかりません。", 404)
    try:
        obj = await run_in_threadpool(
            lambda: s3_client.get_object(Bucket=R2_BUCKET_NAME, Key=rows[0]['image_key'])
        )
        data = await run_in_threadpool(obj['Body'].read)
        ctype = obj.get('ContentType') or 'application/octet-stream'
    except Exception as e:
        print(f"DM画像の取得エラー: {e}")
        return error_page("画像が見つかりません。", 404)
    return Response(
        content=data, media_type=ctype,
        headers={'Cache-Control': 'private, max-age=86400', 'X-Content-Type-Options': 'nosniff'},
    )


@app.get('/api/dm/unread_count')
async def api_dm_unread_count(request: Request):
    return json_resp({"count": await get_unread_dm_count(request)})


# =====================================================================
# グループチャット
# =====================================================================
# 参加者は「作成者(オーナー)と相互フォローで、ブロック関係がない人」だけ。
# 判定はDMと同じくサーバー側で行う。メッセージ・画像は参加者のみ閲覧可。
# 後から参加した人には、参加前の履歴は見せない(group_members.join_after_id)。
# リアルタイム配信はDM用WebSocket(/ws/dm)とRedis Pub/Subをそのまま流用する。

GROUP_MAX_MEMBERS = 20
GROUP_MAX_PER_USER = 30
GROUP_NAME_MAX = 30
GROUP_MAX_LENGTH = 1000
GROUP_HISTORY_LIMIT = 200
GROUP_COOLDOWN_SECONDS = 1
GROUP_CREATE_COOLDOWN_SECONDS = 10
LAST_GROUP_TIMES: dict[int, float] = {}
LAST_GROUP_CREATE_TIMES: dict[int, float] = {}

_GROUP_MSG_SELECT = (
    "SELECT gm.id, gm.sender_id, gm.content, gm.image_key, gm.created_at, gm.reply_to_id, "
    "       u.username, u.public_id, u.icon_path, "
    "       rm.content AS reply_to_content, rm.sender_id AS reply_to_sender_id, "
    "       ru.username AS reply_to_username "
    "FROM group_messages gm LEFT JOIN users u ON u.id = gm.sender_id "
    "LEFT JOIN group_messages rm ON rm.id = gm.reply_to_id AND rm.group_id = gm.group_id "
    "LEFT JOIN users ru ON ru.id = rm.sender_id "
)
_URL_LINK_RE = re.compile(r'(https?://[^\s<>]+)')


async def _ensure_group_schema():
    """グループチャット用テーブルを起動時に用意する(冪等)。"""
    conn = await _get_db_conn()
    async with _db_lock:
        try:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS group_chats (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    owner_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    last_message_at TEXT
                )
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS group_members (
                    group_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    joined_at TEXT NOT NULL DEFAULT (datetime('now')),
                    join_after_id INTEGER NOT NULL DEFAULT 0,
                    last_read_id INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (group_id, user_id)
                )
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_group_members_user ON group_members(user_id)"
            )
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS group_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id INTEGER NOT NULL,
                    sender_id INTEGER NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    image_key TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
            """)
            cur = await conn.execute("PRAGMA table_info(group_messages)")
            group_message_cols = [r[1] for r in await cur.fetchall()]
            await cur.close()
            if group_message_cols and 'reply_to_id' not in group_message_cols:
                await conn.execute("ALTER TABLE group_messages ADD COLUMN reply_to_id INTEGER")
            # グループのアイコン(R2の公開URL)。後から追加した列なので既存DBにはALTERで足す
            cur = await conn.execute("PRAGMA table_info(group_chats)")
            group_chat_cols = [r[1] for r in await cur.fetchall()]
            await cur.close()
            if group_chat_cols and 'icon_path' not in group_chat_cols:
                await conn.execute("ALTER TABLE group_chats ADD COLUMN icon_path TEXT")
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_group_messages_group ON group_messages(group_id, id)"
            )
            await conn.commit()
        except Exception as e:
            print(f"グループチャットのスキーマ作成エラー: {e}")


# =========================
# replies.post_num: スレ内の通し番号(>>N の N)。
#   以前は表示のたびに COUNT(*) で数えていたため、レスが多いスレ(最大20万)では
#   スレ表示・「もっと見る」・検索・新着取得のたびに最大20万行を読み、DBロック(_db_lock)を長く握っていた。
#   投稿時に1度だけ採番して列に保存し、読むときは数えない。
#   ・個別のレス削除は無い(内容の書き換えのみ)ので、番号は「id順の何番目か」と常に一致する
#   ・起動時に未採番分を小分けで埋める(途中で止まっても、次の起動で続きから)
#   ・INSERT 側でも採番するが、それを書いていない投稿経路があってもトリガーで必ず採番される
# =========================
REPLY_POSTNUM_CHUNK = 5000


async def _ensure_reply_post_num():
    try:
        conn = await _get_db_conn()
        async with _db_lock:
            cur = await conn.execute("PRAGMA table_info(replies)")
            cols = [r[1] for r in await cur.fetchall()]
            await cur.close()
            if cols and 'post_num' not in cols:
                await conn.execute("ALTER TABLE replies ADD COLUMN post_num INTEGER")
            await conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_replies_thread_postnum ON replies(thread_id, post_num)")
            await conn.commit()
            cur = await conn.execute("SELECT DISTINCT thread_id FROM replies WHERE post_num IS NULL")
            todo = [r[0] for r in await cur.fetchall()]
            await cur.close()

        filled = 0
        for tid in todo:
            while True:
                async with _db_lock:      # 1回ごとにロックを手放し、他のクエリを待たせすぎない
                    cur = await conn.execute(
                        "SELECT COALESCE(MAX(post_num), 0) FROM replies WHERE thread_id = ?", [tid])
                    base = (await cur.fetchone())[0]
                    await cur.close()
                    cur = await conn.execute(
                        "SELECT id FROM replies WHERE thread_id = ? AND post_num IS NULL ORDER BY id LIMIT ?",
                        [tid, REPLY_POSTNUM_CHUNK])
                    ids = [r[0] for r in await cur.fetchall()]
                    await cur.close()
                    if not ids:
                        break
                    await conn.executemany(
                        "UPDATE replies SET post_num = ? WHERE id = ?",
                        [(base + i + 1, rid) for i, rid in enumerate(ids)])
                    await conn.commit()
                filled += len(ids)
                if len(ids) < REPLY_POSTNUM_CHUNK:
                    break
                await asyncio.sleep(0)
        if filled:
            print(f"replies.post_num を {filled} 件採番しました")

        async with _db_lock:
            await conn.execute(
                "CREATE TRIGGER IF NOT EXISTS trg_replies_post_num AFTER INSERT ON replies "
                "WHEN NEW.post_num IS NULL BEGIN "
                "UPDATE replies SET post_num = "
                "(SELECT COALESCE(MAX(post_num), 0) + 1 FROM replies WHERE thread_id = NEW.thread_id) "
                "WHERE id = NEW.id; END")
            await conn.commit()
    except Exception as e:
        print(f"replies.post_num 準備エラー: {e}")


async def _ensure_perf_indexes():
    """よく使う検索に必要なインデックスを起動時に保証する(IF NOT EXISTSなので何度実行しても安全)。
    users.public_id にインデックスが無く、スレッド表示のJOIN(replies LEFT JOIN users ON public_id)が
    返信1件ごとにusersを全件スキャンしていた。"""
    try:
        conn = await _get_db_conn()
        async with _db_lock:
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_users_public_id ON users(public_id)")
            await conn.commit()
    except Exception as e:
        print(f"パフォーマンス用インデックス作成エラー: {e}")


PAGE_VIEWS_KEEP_DAYS = 30
_db_maint_task = None


async def _db_maintenance_loop():
    """1日1回、保存期間を過ぎたアクセス解析(page_views)を小分けに削除する。
    小分け(2000件ずつ)にするのは、1回の削除でDBロックを長く握って他のクエリを待たせないため。"""
    await asyncio.sleep(600)       # 起動直後の負荷が落ち着いてから
    while True:
        try:
            while True:
                conn = await _get_db_conn()
                async with _db_lock:
                    cur = await conn.execute(
                        "DELETE FROM page_views WHERE rowid IN ("
                        "SELECT rowid FROM page_views WHERE created_at < datetime('now', ?) LIMIT 2000)",
                        [f"-{PAGE_VIEWS_KEEP_DAYS} days"]
                    )
                    deleted = cur.rowcount
                    await cur.close()
                    await conn.commit()
                if deleted < 2000:
                    break
                await asyncio.sleep(0.5)
            # 定期的にWALを切り詰め、DB本体とは別にWALが肥大し続けるのを防ぐ。
            conn = await _get_db_conn()
            async with _db_lock:
                await conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            await _dm_image_log_prune()
            # クエリプランナー用の統計を更新する(変化したテーブルだけ・短時間で終わる)
            conn = await _get_db_conn()
            async with _db_lock:
                await conn.execute("PRAGMA analysis_limit=400")
                await conn.execute("PRAGMA optimize")
        except Exception as e:
            print(f"DBメンテナンスエラー: {e}")
        await asyncio.sleep(86400)


async def _get_group_membership(group_id: int, member_id: int):
    """member_id がグループの参加者なら、グループ情報+自分の参加情報を返す。違えば None。"""
    res = await execute_query(
        "SELECT g.id, g.name, g.owner_id, g.icon_path, m.join_after_id, m.last_read_id "
        "FROM group_chats g JOIN group_members m ON m.group_id = g.id "
        "WHERE g.id = ? AND m.user_id = ?",
        [group_id, member_id]
    )
    return res[0] if res else None


async def _group_members(group_id: int) -> list:
    return await execute_query(
        "SELECT u.id, u.username, u.public_id, u.icon_path "
        "FROM group_members m JOIN users u ON u.id = m.user_id "
        "WHERE m.group_id = ? ORDER BY m.rowid",
        [group_id]
    ) or []


def _group_msg_out(row: dict, member_id: int, linkify: bool = False) -> dict:
    """DB行を画面/配信用のdictにする。contentは保存時にhtml.escape済み。"""
    content = str(row.get('content') or '')
    if linkify and content:
        content = _URL_LINK_RE.sub(
            r'<a href="\1" target="_blank" rel="noopener noreferrer nofollow">\1</a>', content
        )
    reply_to = None
    if row.get('reply_to_id') and row.get('reply_to_sender_id') is not None:
        reply_to = {
            'id': row['reply_to_id'],
            'sender_name': row.get('reply_to_username') or '退会したユーザー',
            'content': html.unescape(str(row.get('reply_to_content') or ''))[:80],
        }
    return {
        'id': row['id'],
        'content': content,
        'image_url': f"/group/image/{row['id']}" if row.get('image_key') else None,
        'created_at': _to_jst_string(row.get('created_at')),
        'is_mine': row['sender_id'] == member_id,
        'sender_name': row.get('username') or '退会したユーザー',
        'sender_public_id': row.get('public_id'),
        'sender_icon': row.get('icon_path'),
        'reply_to': reply_to,
    }


async def _group_candidates(owner_id: int, public_ids: list[str], skip_ids=()):
    """public_id のうち、ownerと相互フォローで、ブロック関係がなく実在する人を返す。
    skip_ids(自分自身・既に参加済み)は対象から外す。戻り値: (有効なユーザー行, 全員有効か)"""
    pids = [p for p in public_ids if p]
    if not pids:
        return [], True
    ph = ','.join('?' * len(pids))
    rows = await execute_query(
        f"SELECT u.id, u.username, u.public_id FROM users u "
        f"WHERE u.public_id IN ({ph}) "
        f"AND EXISTS (SELECT 1 FROM follows a WHERE a.follower_id = ? AND a.followee_id = u.id) "
        f"AND EXISTS (SELECT 1 FROM follows b WHERE b.follower_id = u.id AND b.followee_id = ?) "
        f"AND NOT EXISTS (SELECT 1 FROM blocks k WHERE "
        f"    (k.blocker_id = ? AND k.blocked_id = u.id) OR (k.blocker_id = u.id AND k.blocked_id = ?))",
        [*pids, owner_id, owner_id, owner_id, owner_id]
    ) or []
    skip = set(skip_ids)
    rows = [r for r in rows if r['id'] not in skip and r['id'] != owner_id]
    return rows, len(rows) == len(set(pids))


async def _blocked_with_group(new_ids: list[int], existing_ids: list[int]) -> bool:
    """新規メンバーと(既存+新規)メンバーの間にブロック関係があるか。"""
    if not new_ids:
        return False
    all_ids = list(dict.fromkeys([*existing_ids, *new_ids]))
    ph_new = ','.join('?' * len(new_ids))
    ph_all = ','.join('?' * len(all_ids))
    res = await execute_query(
        f"SELECT COUNT(*) AS cnt FROM blocks WHERE "
        f"(blocker_id IN ({ph_new}) AND blocked_id IN ({ph_all})) OR "
        f"(blocked_id IN ({ph_new}) AND blocker_id IN ({ph_all}))",
        [*new_ids, *all_ids, *new_ids, *all_ids]
    )
    return bool(res) and res[0]['cnt'] > 0


async def _groups_joined_count(member_id: int) -> int:
    res = await execute_query(
        "SELECT COUNT(*) AS cnt FROM group_members WHERE user_id = ?", [member_id]
    )
    return res[0]['cnt'] if res else 0


async def get_unread_group_count(member_id) -> int:
    if not member_id:
        return 0
    res = await execute_query(
        "SELECT COUNT(*) AS cnt FROM group_messages gm "
        "JOIN group_members m ON m.group_id = gm.group_id AND m.user_id = ? "
        "WHERE gm.id > m.last_read_id AND gm.id > m.join_after_id AND gm.sender_id != ?",
        [member_id, member_id]
    )
    return res[0]['cnt'] if res else 0


# ---- 書き込み系(トランザクション単位でまとめる) ----
async def _group_create_tx(name: str, owner_id: int, member_ids: list[int]):
    conn = await _get_db_conn()
    async with _db_lock:
        try:
            cur = await conn.execute(
                "INSERT INTO group_chats (name, owner_id) VALUES (?, ?)", [name, owner_id]
            )
            gid = cur.lastrowid
            await cur.close()
            await conn.executemany(
                "INSERT INTO group_members (group_id, user_id) VALUES (?, ?)",
                [(gid, uid) for uid in [owner_id, *member_ids]]
            )
            await conn.commit()
            return gid
        except Exception as e:
            try:
                await conn.rollback()
            except Exception:
                pass
            print(f"グループ作成エラー: {e}")
            return None


async def _group_add_members_tx(group_id: int, user_ids: list[int]) -> bool:
    conn = await _get_db_conn()
    async with _db_lock:
        try:
            cur = await conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM group_messages WHERE group_id = ?", [group_id]
            )
            row = await cur.fetchone()
            await cur.close()
            mx = int(row[0]) if row else 0
            # 参加前の履歴は見せない(join_after_id)・参加時点で未読は0
            await conn.executemany(
                "INSERT OR IGNORE INTO group_members (group_id, user_id, join_after_id, last_read_id) "
                "VALUES (?, ?, ?, ?)",
                [(group_id, uid, mx, mx) for uid in user_ids]
            )
            await conn.commit()
            return True
        except Exception as e:
            try:
                await conn.rollback()
            except Exception:
                pass
            print(f"グループメンバー追加エラー: {e}")
            return False


async def _group_insert_message(group_id: int, sender_id: int, content: str, image_key, reply_to_id=None):
    conn = await _get_db_conn()
    async with _db_lock:
        try:
            cur = await conn.execute(
                "INSERT INTO group_messages (group_id, sender_id, content, image_key, reply_to_id) "
                "VALUES (?, ?, ?, ?, ?)",
                [group_id, sender_id, content, image_key, reply_to_id]
            )
            mid = cur.lastrowid
            await cur.close()
            await conn.execute(
                "UPDATE group_chats SET last_message_at = datetime('now') WHERE id = ?", [group_id]
            )
            # 送信者自身の分は既読扱い
            await conn.execute(
                "UPDATE group_members SET last_read_id = ? "
                "WHERE group_id = ? AND user_id = ? AND last_read_id < ?",
                [mid, group_id, sender_id, mid]
            )
            await conn.commit()
            return mid
        except Exception as e:
            try:
                await conn.rollback()
            except Exception:
                pass
            print(f"グループメッセージ保存エラー: {e}")
            return None


async def _group_leave_tx(group_id: int, member_id: int, new_owner_id=None, delete_group=False):
    """退出(必要ならオーナー交代)、または最後の1人なら会話ごと削除。削除時は画像キーを返す。"""
    conn = await _get_db_conn()
    async with _db_lock:
        try:
            keys = []
            if delete_group:
                cur = await conn.execute(
                    "SELECT image_key FROM group_messages WHERE group_id = ? AND image_key IS NOT NULL",
                    [group_id]
                )
                keys = [r[0] for r in await cur.fetchall()]
                await cur.close()
                await conn.execute("DELETE FROM group_messages WHERE group_id = ?", [group_id])
                await conn.execute("DELETE FROM group_members WHERE group_id = ?", [group_id])
                await conn.execute("DELETE FROM group_chats WHERE id = ?", [group_id])
            else:
                await conn.execute(
                    "DELETE FROM group_members WHERE group_id = ? AND user_id = ?", [group_id, member_id]
                )
                if new_owner_id:
                    await conn.execute(
                        "UPDATE group_chats SET owner_id = ? WHERE id = ?", [new_owner_id, group_id]
                    )
            await conn.commit()
            return True, keys
        except Exception as e:
            try:
                await conn.rollback()
            except Exception:
                pass
            print(f"グループ退出エラー: {e}")
            return False, []


async def _group_broadcast(user_ids: list[int], payload: dict):
    """参加者全員のWebSocket(全worker)へ配信する。"""
    if not user_ids:
        return
    await asyncio.gather(
        *[dm_manager.send_to_user(uid, payload) for uid in user_ids],
        return_exceptions=True
    )


# ---------------------------------------------------------------------
# 画面
# ---------------------------------------------------------------------
_MUTUALS_SQL = (
    "SELECT u.username, u.public_id, u.icon_path FROM follows f1 "
    "JOIN follows f2 ON f2.follower_id = f1.followee_id AND f2.followee_id = f1.follower_id "
    "JOIN users u ON u.id = f1.followee_id "
    "WHERE f1.follower_id = ? {extra} ORDER BY u.username LIMIT 200"
)


@app.get('/groups')
async def group_list(request: Request):
    # グループ一覧はDMと統合して /messages に一本化した。古いリンク・ブックマーク用の転送。
    return RedirectResponse(url='/messages', status_code=301)


@app.get('/groups/{group_id}')
async def group_chat_page(request: Request, group_id: int):
    return await _render_messages_page(request, 'group', group_id)


# ---------------------------------------------------------------------
# API
# ---------------------------------------------------------------------
@app.get('/api/groups/unread_count')
async def api_group_unread_count(request: Request):
    return json_resp({"count": await get_unread_group_count(request.session.get('member_id'))})


@app.post('/api/groups')
async def api_group_create(request: Request):
    member_id, err = await _require_member(request)
    if err:
        return err
    body = await get_json_silent(request) or {}
    name = re.sub(r'\s+', ' ', str(body.get('name') or '')).strip()
    if not name or len(name) > GROUP_NAME_MAX:
        return json_resp({"success": False, "error": f"グループ名は1〜{GROUP_NAME_MAX}文字で入力してください。"}, 400)

    raw_ids = body.get('public_ids')
    if not isinstance(raw_ids, list):
        return json_resp({"success": False, "error": "メンバーの指定が不正です。"}, 400)
    pids = list(dict.fromkeys(str(p) for p in raw_ids if isinstance(p, str)))[:GROUP_MAX_MEMBERS + 5]
    if not pids:
        return json_resp({"success": False, "error": "メンバーを1人以上選んでください。"}, 400)
    if 1 + len(pids) > GROUP_MAX_MEMBERS:
        return json_resp({"success": False, "error": f"メンバーは自分を含めて{GROUP_MAX_MEMBERS}人までです。"}, 400)
    if await _groups_joined_count(member_id) >= GROUP_MAX_PER_USER:
        return json_resp({"success": False, "error": f"参加できるグループは{GROUP_MAX_PER_USER}個までです。"}, 400)

    users, all_ok = await _group_candidates(member_id, pids)
    if not users or not all_ok:
        return json_resp({"success": False, "error": "相互フォローでない、またはブロック関係にあるユーザーは追加できません。"}, 400)
    new_ids = [u['id'] for u in users]
    if await _blocked_with_group(new_ids, [member_id]):
        return json_resp({"success": False, "error": "ブロック関係にあるユーザー同士は同じグループに入れられません。"}, 400)

    now = time.time()
    last = LAST_GROUP_CREATE_TIMES.get(member_id)
    if last is not None and now - last < GROUP_CREATE_COOLDOWN_SECONDS:
        return json_resp({"success": False, "error": "作成が速すぎます。少し待ってください。"}, 429)
    LAST_GROUP_CREATE_TIMES[member_id] = now

    gid = await _group_create_tx(name, member_id, new_ids)
    if not gid:
        return json_resp({"success": False, "error": "グループの作成に失敗しました。"}, 500)
    return json_resp({"success": True, "group_id": gid, "url": f"/groups/{gid}"})


@app.post('/api/groups/{group_id}/send')
async def api_group_send(request: Request, group_id: int):
    member_id, err = await _require_member(request)
    if err:
        return err
    membership = await _get_group_membership(group_id, member_id)
    if not membership:
        return json_resp({"success": False, "error": "このグループには参加していません。"}, 403)

    upload = None
    reply_raw = None
    if 'multipart/form-data' in (request.headers.get('content-type') or '').lower():
        form = await request.form()
        content = (form.get('content') or '').strip()
        up = form.get('image')
        if up is not None and getattr(up, 'filename', ''):
            upload = up
        reply_raw = form.get('reply_to_id')
    else:
        body = await get_json_silent(request) or {}
        content = (body.get('content') or '').strip()
        reply_raw = body.get('reply_to_id')

    reply_to_id = None
    if reply_raw not in (None, ''):
        try:
            reply_to_id = int(reply_raw)
            if reply_to_id <= 0:
                raise ValueError
        except (TypeError, ValueError):
            return json_resp({"success": False, "error": "返信先の指定が正しくありません。"}, 400)

    if not content and upload is None:
        return json_resp({"success": False, "error": "本文が空です。"}, 400)
    if len(content) > GROUP_MAX_LENGTH:
        return json_resp({"success": False, "error": f"本文は{GROUP_MAX_LENGTH}文字以内にしてください。"}, 400)

    if reply_to_id is not None:
        target_message = await execute_query(
            "SELECT id FROM group_messages WHERE id = ? AND group_id = ? AND id > ?",
            [reply_to_id, group_id, membership['join_after_id']]
        )
        if not target_message:
            return json_resp({"success": False, "error": "返信先メッセージが見つかりません。"}, 400)

    now = time.time()
    last = LAST_GROUP_TIMES.get(member_id)
    if last is not None and now - last < GROUP_COOLDOWN_SECONDS:
        return json_resp({"success": False, "error": "送信が速すぎます。少し待ってください。"}, 429)
    LAST_GROUP_TIMES[member_id] = now

    safe_content = html.escape(content)
    image_key = None
    if upload is not None:
        image_key, img_err, img_status = await _dm_store_image(upload, member_id)
        if img_err:
            return json_resp({"success": False, "error": img_err}, img_status)

    mid = await _group_insert_message(group_id, member_id, safe_content, image_key, reply_to_id)
    if not mid:
        await _delete_r2_key(image_key)
        return json_resp({"success": False, "error": "送信に失敗しました。"}, 500)

    res = await execute_query(_GROUP_MSG_SELECT + "WHERE gm.id = ?", [mid])
    if not res:
        return json_resp({"success": False, "error": "送信に失敗しました。"}, 500)
    out = _group_msg_out(res[0], member_id)

    member_ids = [r['user_id'] for r in (await execute_query(
        "SELECT user_id FROM group_members WHERE group_id = ?", [group_id]
    ) or [])]
    await _group_broadcast(member_ids, {
        "type": "group_new",
        "group_id": group_id,
        "group_name": membership['name'],
        "from_public_id": out['sender_public_id'],
        "from_username": out['sender_name'],
        "message": {**out, "is_mine": False},
    })
    return json_resp({"success": True, "message": out})


@app.get('/api/groups/{group_id}/poll')
async def api_group_poll(request: Request, group_id: int):
    """WebSocketが届かない環境向けの保険。after_id より新しいメッセージだけ返す。"""
    member_id, err = await _require_member(request)
    if err:
        return err
    membership = await _get_group_membership(group_id, member_id)
    if not membership:
        return json_resp({"success": False, "removed": True, "error": "このグループには参加していません。"}, 404)

    try:
        after_id = int(request.query_params.get('after_id') or 0)
    except (TypeError, ValueError):
        after_id = 0
    after_id = max(after_id, membership['join_after_id'], 0)

    rows = await execute_query(
        _GROUP_MSG_SELECT + "WHERE gm.group_id = ? AND gm.id > ? ORDER BY gm.id ASC LIMIT 50",
        [group_id, after_id]
    ) or []

    # ここまで見た = 既読。クライアント由来の値でも実在するメッセージIDを超えないよう丸める
    target = max(after_id, rows[-1]['id'] if rows else 0)
    if target > membership['last_read_id']:
        await execute_query(
            "UPDATE group_members SET last_read_id = "
            "  (SELECT MIN(?, COALESCE(MAX(id), 0)) FROM group_messages WHERE group_id = ?) "
            "WHERE group_id = ? AND user_id = ? AND last_read_id < ?",
            [target, group_id, group_id, member_id, target]
        )

    retracted = await execute_query(
        "SELECT id FROM group_messages WHERE group_id = ? AND id > ? AND content = ? "
        "ORDER BY id DESC LIMIT 100",
        [group_id, membership['join_after_id'], RETRACTED_TEXT]
    ) or []
    return {
        "success": True,
        "messages": [_group_msg_out(r, member_id) for r in rows],
        "retracted_ids": [x['id'] for x in retracted],
        "retracted_text": RETRACTED_TEXT,
    }


@app.post('/api/groups/message/{message_id}/retract')
async def api_group_retract(request: Request, message_id: int):
    """自分が送ったグループメッセージを送信取り消しする(DMと同じ仕様)。"""
    member_id, err = await _require_member(request)
    if err:
        return err
    rows = await execute_query(
        "SELECT gm.id, gm.group_id, gm.sender_id, gm.content, gm.image_key "
        "FROM group_messages gm JOIN group_members m ON m.group_id = gm.group_id AND m.user_id = ? "
        "WHERE gm.id = ?",
        [member_id, message_id]
    )
    if not rows:
        return json_resp({"success": False, "error": "メッセージが見つかりません。"}, 404)
    m = rows[0]
    if m['sender_id'] != member_id:
        return json_resp({"success": False, "error": "自分が送ったメッセージだけ取り消せます。"}, 403)
    if (m.get('content') or '') == RETRACTED_TEXT and not m.get('image_key'):
        return json_resp({"success": False, "error": "すでに取り消されています。"}, 400)

    try:
        await execute_query(
            "UPDATE group_messages SET content = ?, image_key = NULL WHERE id = ? AND sender_id = ?",
            [RETRACTED_TEXT, message_id, member_id]
        )
    except Exception as e:
        print(f"グループ取り消しエラー: {e}")
        return json_resp({"success": False, "error": "取り消しに失敗しました。"}, 500)

    await _delete_r2_key(m.get('image_key'))
    member_ids = [r['user_id'] for r in (await execute_query(
        "SELECT user_id FROM group_members WHERE group_id = ?", [m['group_id']]
    ) or [])]
    await _group_broadcast(member_ids, {
        "type": "group_retracted", "group_id": m['group_id'],
        "message_id": message_id, "text": RETRACTED_TEXT,
    })
    return {"success": True, "text": RETRACTED_TEXT}


@app.get('/group/image/{message_id}')
async def group_image(request: Request, message_id: int):
    """グループの添付画像を配信する。そのグループの参加者(かつ参加後のメッセージ)だけ見られる。"""
    if not is_member_logged_in(request):
        return error_page("ログインが必要です。", 401)
    member_id = request.session.get('member_id')
    rows = await execute_query(
        "SELECT gm.image_key FROM group_messages gm "
        "JOIN group_members m ON m.group_id = gm.group_id AND m.user_id = ? "
        "WHERE gm.id = ? AND gm.image_key IS NOT NULL AND gm.id > m.join_after_id",
        [member_id, message_id]
    )
    if not rows:
        return error_page("画像が見つかりません。", 404)
    try:
        obj = await run_in_threadpool(
            lambda: s3_client.get_object(Bucket=R2_BUCKET_NAME, Key=rows[0]['image_key'])
        )
        data = await run_in_threadpool(obj['Body'].read)
        ctype = obj.get('ContentType') or 'application/octet-stream'
    except Exception as e:
        print(f"グループ画像の取得エラー: {e}")
        return error_page("画像が見つかりません。", 404)
    return Response(
        content=data, media_type=ctype,
        headers={'Cache-Control': 'private, max-age=86400', 'X-Content-Type-Options': 'nosniff'},
    )


GROUP_ICON_PREFIX = 'group_icons/'


async def _group_icon_broadcast(group_id: int, icon_path):
    ids = [r['id'] for r in await _group_members(group_id)]
    await _group_broadcast(ids, {"type": "group_updated", "group_id": group_id, "icon_path": icon_path})


@app.post('/api/groups/{group_id}/icon')
async def api_group_icon_set(request: Request, group_id: int):
    """グループのアイコンを変更する(オーナーのみ)。画像はユーザーアイコンと同じ処理で正方形のWebPにする。"""
    member_id, err = await _require_member(request)
    if err:
        return err
    membership = await _get_group_membership(group_id, member_id)
    if not membership:
        return json_resp({"success": False, "error": "このグループには参加していません。"}, 403)
    if membership['owner_id'] != member_id:
        return json_resp({"success": False, "error": "アイコンを変更できるのはグループの作成者(オーナー)だけです。"}, 403)

    form = await request.form()
    upload = form.get('icon')
    if upload is None or not getattr(upload, 'filename', ''):
        return json_resp({"success": False, "error": "画像を選んでください。"}, 400)
    ext = os.path.splitext(secure_filename(upload.filename))[1].lower()
    if ext not in ALLOWED_AVATAR_EXTENSIONS or upload.content_type not in ALLOWED_AVATAR_CONTENT_TYPES:
        return json_resp({"success": False, "error": "画像は jpg / png / webp / gif のみ使えます。"}, 400)
    contents = await upload.read()
    if len(contents) > MAX_AVATAR_SIZE_BYTES:
        return json_resp({"success": False, "error": "画像は3MB以下にしてください。"}, 400)

    try:
        webp_bytes = await security_guard.run_image_job(process_avatar_image, contents)
    except security_guard.ImageBusy:
        return json_resp({"success": False, "error": "画像の処理が混み合っています。少し待ってからお試しください。"}, 503)
    except (ValueError, Image.DecompressionBombError):
        return json_resp({"success": False, "error": "画像を読み込めませんでした。別の画像でお試しください。"}, 400)
    except Exception as e:
        print(f"グループアイコン画像処理エラー: {e}")
        return json_resp({"success": False, "error": "画像の処理に失敗しました。"}, 500)

    key = f"{GROUP_ICON_PREFIX}{group_id}_{uuid.uuid4().hex}.webp"
    try:
        await run_in_threadpool(
            s3_client.put_object,
            Bucket=R2_BUCKET_NAME, Key=key, Body=webp_bytes, ContentType='image/webp',
            CacheControl='public, max-age=31536000, immutable',
        )
        icon_path = f"{R2_PUBLIC_URL.rstrip('/')}/{key}"
        await execute_query("UPDATE group_chats SET icon_path = ? WHERE id = ?", [icon_path, group_id])
    except Exception as e:
        print(f"グループアイコン保存エラー: {e}")
        return json_resp({"success": False, "error": "アップロードに失敗しました。"}, 500)

    await _delete_r2_key(_r2_key_from_url(membership.get('icon_path')))   # 古い画像は消す
    try:
        await _group_icon_broadcast(group_id, icon_path)
    except Exception as e:
        print(f"グループアイコン変更の通知エラー: {e}")
    return json_resp({"success": True, "icon_path": icon_path})


@app.post('/api/groups/{group_id}/icon/remove')
async def api_group_icon_remove(request: Request, group_id: int):
    """グループのアイコンを元に戻す(オーナーのみ)。"""
    member_id, err = await _require_member(request)
    if err:
        return err
    membership = await _get_group_membership(group_id, member_id)
    if not membership:
        return json_resp({"success": False, "error": "このグループには参加していません。"}, 403)
    if membership['owner_id'] != member_id:
        return json_resp({"success": False, "error": "アイコンを変更できるのはグループの作成者(オーナー)だけです。"}, 403)
    await execute_query("UPDATE group_chats SET icon_path = NULL WHERE id = ?", [group_id])
    await _delete_r2_key(_r2_key_from_url(membership.get('icon_path')))
    try:
        await _group_icon_broadcast(group_id, None)
    except Exception as e:
        print(f"グループアイコン変更の通知エラー: {e}")
    return json_resp({"success": True, "icon_path": None})


@app.post('/api/groups/{group_id}/members')
async def api_group_add_members(request: Request, group_id: int):
    """メンバー追加(オーナーのみ)。追加できるのはオーナーと相互フォローでブロック関係のない人。"""
    member_id, err = await _require_member(request)
    if err:
        return err
    membership = await _get_group_membership(group_id, member_id)
    if not membership:
        return json_resp({"success": False, "error": "このグループには参加していません。"}, 403)
    if membership['owner_id'] != member_id:
        return json_resp({"success": False, "error": "メンバーを追加できるのはグループの作成者(オーナー)だけです。"}, 403)

    body = await get_json_silent(request) or {}
    raw_ids = body.get('public_ids')
    if not isinstance(raw_ids, list):
        return json_resp({"success": False, "error": "メンバーの指定が不正です。"}, 400)
    pids = list(dict.fromkeys(str(p) for p in raw_ids if isinstance(p, str)))[:GROUP_MAX_MEMBERS + 5]
    if not pids:
        return json_resp({"success": False, "error": "追加するメンバーを選んでください。"}, 400)

    current = await _group_members(group_id)
    current_ids = [r['id'] for r in current]
    users, all_ok = await _group_candidates(member_id, pids, skip_ids=current_ids)
    if not users or not all_ok:
        return json_resp({"success": False, "error": "相互フォローでない、ブロック関係がある、または既に参加済みのユーザーが含まれています。"}, 400)
    if len(current_ids) + len(users) > GROUP_MAX_MEMBERS:
        return json_resp({"success": False, "error": f"メンバーは{GROUP_MAX_MEMBERS}人までです。"}, 400)
    new_ids = [u['id'] for u in users]
    if await _blocked_with_group(new_ids, current_ids):
        return json_resp({"success": False, "error": "ブロック関係にあるユーザー同士は同じグループに入れられません。"}, 400)

    if not await _group_add_members_tx(group_id, new_ids):
        return json_resp({"success": False, "error": "追加に失敗しました。"}, 500)
    return json_resp({"success": True, "added": len(new_ids)})


@app.post('/api/groups/{group_id}/members/{public_id}/remove')
async def api_group_remove_member(request: Request, group_id: int, public_id: str):
    """メンバーを外す(オーナーのみ)。"""
    member_id, err = await _require_member(request)
    if err:
        return err
    membership = await _get_group_membership(group_id, member_id)
    if not membership:
        return json_resp({"success": False, "error": "このグループには参加していません。"}, 403)
    if membership['owner_id'] != member_id:
        return json_resp({"success": False, "error": "メンバーを外せるのはグループの作成者(オーナー)だけです。"}, 403)
    target_id = await _user_id_by_public_id(public_id)
    if not target_id or target_id == member_id:
        return json_resp({"success": False, "error": "対象のユーザーが不正です。"}, 400)
    if not await _get_group_membership(group_id, target_id):
        return json_resp({"success": False, "error": "そのユーザーは参加していません。"}, 404)

    await execute_query(
        "DELETE FROM group_members WHERE group_id = ? AND user_id = ?", [group_id, target_id]
    )
    await dm_manager.send_to_user(target_id, {"type": "group_removed", "group_id": group_id})
    return json_resp({"success": True})


@app.post('/api/groups/{group_id}/leave')
async def api_group_leave(request: Request, group_id: int):
    """退出。オーナーが抜けるときは最も早く参加した人に引き継ぐ。最後の1人が抜けたら会話ごと削除。"""
    member_id, err = await _require_member(request)
    if err:
        return err
    membership = await _get_group_membership(group_id, member_id)
    if not membership:
        return json_resp({"success": False, "error": "このグループには参加していません。"}, 403)

    others = [r['id'] for r in await _group_members(group_id) if r['id'] != member_id]
    if not others:
        ok, keys = await _group_leave_tx(group_id, member_id, delete_group=True)
        if ok:
            for k in keys:
                await _delete_r2_key(k)
            await _delete_r2_key(_r2_key_from_url(membership.get('icon_path')))
    else:
        new_owner = others[0] if membership['owner_id'] == member_id else None
        ok, _ = await _group_leave_tx(group_id, member_id, new_owner_id=new_owner)
    if not ok:
        return json_resp({"success": False, "error": "退出に失敗しました。"}, 500)
    return json_resp({"success": True})


@app.post('/api/groups/{group_id}/delete')
async def api_group_delete(request: Request, group_id: int):
    """グループを削除する(オーナーのみ)。メッセージ・画像・メンバー情報をすべて消し、他のメンバーへ通知する。"""
    member_id, err = await _require_member(request)
    if err:
        return err
    membership = await _get_group_membership(group_id, member_id)
    if not membership:
        return json_resp({"success": False, "error": "このグループには参加していません。"}, 403)
    if membership['owner_id'] != member_id:
        return json_resp({"success": False, "error": "グループを削除できるのは作成者(オーナー)だけです。"}, 403)

    other_ids = [r['id'] for r in await _group_members(group_id) if r['id'] != member_id]
    ok, keys = await _group_leave_tx(group_id, member_id, delete_group=True)
    if not ok:
        return json_resp({"success": False, "error": "削除に失敗しました。"}, 500)
    for k in keys:
        try:
            await _delete_r2_key(k)
        except Exception as e:
            print(f"グループ削除時の画像削除エラー: {e}")
    await _delete_r2_key(_r2_key_from_url(membership.get('icon_path')))
    for uid in other_ids:
        try:
            await dm_manager.send_to_user(uid, {"type": "group_deleted", "group_id": group_id})
        except Exception as e:
            print(f"グループ削除の通知エラー: {e}")
    return json_resp({"success": True})


# ---------------------------------------------------------------------
# 通報
# ---------------------------------------------------------------------
@app.post('/api/report')
async def api_report(request: Request):
    member_id, err = await _require_member(request)
    if err:
        return err

    body = await get_json_silent(request) or {}
    target_type = (body.get('target_type') or '').strip()
    target_id = str(body.get('target_id') or '').strip()
    reason = (body.get('reason') or '').strip()
    detail = (body.get('detail') or '').strip()[:500]

    if target_type not in ('user', 'thread', 'reply', 'dm', 'market_item'):
        return json_resp({"success": False, "error": "通報対象が不正です。"}, 400)
    if not target_id:
        return json_resp({"success": False, "error": "通報対象が指定されていません。"}, 400)
    if reason not in REPORT_REASONS:
        return json_resp({"success": False, "error": "通報理由が不正です。"}, 400)

    # 取引所の商品を通報する場合は、対象が実在するか(削除済みでないか)を確認する。
    # 存在しないIDへの通報が並ぶと管理画面の対応が空振りになるため。
    if target_type == 'market_item':
        try:
            market_item_id = int(target_id)
        except (TypeError, ValueError):
            return json_resp({"success": False, "error": "通報対象が不正です。"}, 400)
        reported_item = await market_service.get_item(market_item_id)
        if not reported_item or reported_item['status'] != 'active':
            return json_resp({"success": False, "error": "その商品は見つかりませんでした。"}, 404)
        target_id = str(market_item_id)

    try:
        # 同一対象への重複通報を防ぐ（未対応のものが既にあれば受け付けたことにする）
        dup = await execute_query(
            "SELECT id FROM reports WHERE reporter_id = ? AND target_type = ? "
            "AND target_id = ? AND status = 'open' LIMIT 1",
            [member_id, target_type, target_id]
        )
        if dup:
            return json_resp({"success": True, "already": True})

        await execute_query(
            "INSERT INTO reports (reporter_id, target_type, target_id, reason, detail) "
            "VALUES (?, ?, ?, ?, ?)",
            [member_id, target_type, target_id, reason, html.escape(detail)]
        )
    except Exception as e:
        print(f"通報登録エラー: {e}")
        return json_resp({"success": False, "error": "通報の送信に失敗しました。"}, 500)

    # 「荒らし」の通報が一定数たまったら、通報者には何も知らせずにサイレントBAN(失敗しても通報自体は成功扱い)
    if target_type == 'reply' and reason == 'troll':
        try:
            await _auto_shadow_from_reports(int(target_id))
        except Exception as e:
            print(f"通報による自動BANの判定エラー: {e}")

    return json_resp({"success": True})


async def _describe_target(tt, tid):
    """推薦・サイレントBAN一覧に出す「対象」の表示用情報。戻り値: (表示名, リンク, 本文の抜粋)"""
    label, url, excerpt = f"{tt} {tid}", None, None
    try:
        if tt == 'reply' and str(tid).isdigit():
            rr = await execute_query("SELECT thread_id, author, content FROM replies WHERE id = ?", [int(tid)])
            if rr:
                label = f"レス #{tid}（{rr[0].get('author') or '名無しさん'}）"
                url = f"/thread/{rr[0]['thread_id']}"
                excerpt = (rr[0].get('content') or '')[:200]
            else:
                label = f"レス #{tid}（見つかりません）"
        elif tt == 'thread' and str(tid).isdigit():
            tr = await execute_query("SELECT title FROM threads WHERE id = ?", [int(tid)])
            label = f"スレッド #{tid}" + (f"「{tr[0]['title']}」" if tr else "（見つかりません）")
            url = f"/thread/{tid}" if tr else None
        elif tt in ('user', 'dm'):
            ur = await execute_query("SELECT username FROM users WHERE public_id = ?", [tid])
            label = f"ユーザー {ur[0]['username']}" if ur else f"ユーザー {tid}（存在しません）"
            url = f"/profile/{tid}" if ur else None
    except Exception as e:
        print(f"対象の説明取得エラー: {e}")
    return label, url, excerpt


async def _build_ban_lists():
    """管理ダッシュボード用: 有効なサイレントBAN全件と、BAN全件(会員・cookie・端末・fp・IP)の一覧を作る。
    戻り値: (shadow_all, ban_all)。どちらも表示用の辞書のリスト。"""
    async def _q(sql, params=None):
        try:
            return await execute_query(sql, params or []) or []
        except Exception as e:
            print(f"BAN一覧の取得エラー: {e}")
            return []

    now_iso = datetime.utcnow().isoformat()
    shadow_rows = await _q(
        "SELECT shadow_key, reason, banned_at, expires_at FROM shadow_bans "
        "WHERE expires_at IS NULL OR expires_at > ? ORDER BY banned_at DESC LIMIT 300", [now_iso])
    member_rows = await _q(
        "SELECT public_id, reason, banned_at FROM banned_members ORDER BY banned_at DESC LIMIT 200")
    token_rows = await _q(
        "SELECT token, reason, banned_at FROM banned_tokens ORDER BY banned_at DESC LIMIT 200")
    device_rows = await _q(
        "SELECT ip_key, device_hash, reason, banned_at FROM banned_devices ORDER BY banned_at DESC LIMIT 200")
    fp_rows = await _q(
        "SELECT fp, reason, banned_at FROM banned_fps ORDER BY banned_at DESC LIMIT 200")
    ip_rows = await _q("SELECT ip_address FROM banned_ips LIMIT 100")

    # 識別子 -> 名前の引き当て(まとめて取得して往復を減らす)
    tokens, pids = [], []
    for r in shadow_rows:
        k = r.get('shadow_key') or ''
        if k[:1] in ('t', 'd'):
            tokens.append(k[2:])
        elif k[:1] == 'm':
            pids.append(k[2:])
    tokens += [r['token'] for r in token_rows if r.get('token')]
    pids += [r['public_id'] for r in member_rows if r.get('public_id')]
    tokens = list(dict.fromkeys(t for t in tokens if t))
    pids = list(dict.fromkeys(p for p in pids if p))

    posters, names = {}, {}
    for i in range(0, len(tokens), 90):
        chunk = tokens[i:i + 90]
        ph = ",".join("?" * len(chunk))
        rows = await _q(
            f"SELECT visitor_token AS tk, author, COUNT(*) AS c, MAX(id) AS last_id FROM replies "
            f"WHERE visitor_token IN ({ph}) GROUP BY visitor_token", chunk)
        for r in rows:
            posters[r['tk']] = r
    for i in range(0, len(pids), 90):
        chunk = pids[i:i + 90]
        ph = ",".join("?" * len(chunk))
        rows = await _q(f"SELECT public_id, username FROM users WHERE public_id IN ({ph})", chunk)
        for r in rows:
            names[r['public_id']] = r.get('username')

    def _short(v):
        v = v or ''
        return v if len(v) <= 12 else v[:8] + '…'

    def _poster_label(tk):
        p = posters.get(tk)
        if not p:
            return '書き込み履歴なし', None
        return f"{p.get('author') or '名無しさん'}（書き込み{p.get('c')}件）", None

    def _member_label(pid):
        nm = names.get(pid)
        return (nm, f"/profile/{pid}") if nm else ('(アカウント削除済み・不明)', None)

    shadow_all = []
    for r in shadow_rows:
        k = r.get('shadow_key') or ''
        kind = {'t': 'cookie', 'd': '端末', 'm': '会員'}.get(k[:1], '?')
        val = k[2:]
        if k[:1] == 'm':
            who, url = _member_label(val)
            ident = val
        else:
            who, url = _poster_label(val)
            ident = _short(val)
        reason = r.get('reason') or ''
        shadow_all.append({
            'kind': kind, 'ident': ident, 'who': who, 'url': url, 'key': k,
            'reason': reason, 'cascade': reason.startswith('cascade:'),
            'banned_at': _to_jst_string(r.get('banned_at')),
            'expires_at': _to_jst_string(r.get('expires_at')) if r.get('expires_at') else '無期限',
        })

    ban_all = []
    for r in member_rows:
        who, url = _member_label(r['public_id'])
        ban_all.append({'kind': '会員', 'ident': r['public_id'], 'who': who, 'url': url,
                        'rk': 'member', 'k1': r['public_id'], 'k2': '',
                        'reason': r.get('reason') or '', '_ts': r.get('banned_at') or ''})
    for r in token_rows:
        who, url = _poster_label(r['token'])
        ban_all.append({'kind': 'cookie', 'ident': _short(r['token']), 'who': who, 'url': url,
                        'rk': 'token', 'k1': r['token'], 'k2': '',
                        'reason': r.get('reason') or '', '_ts': r.get('banned_at') or ''})
    for r in device_rows:
        ban_all.append({'kind': 'IP+端末', 'ident': f"{r.get('ip_key')} / {_short(r.get('device_hash'))}",
                        'who': '', 'url': None,
                        'rk': 'device', 'k1': r.get('ip_key') or '', 'k2': r.get('device_hash') or '',
                        'reason': r.get('reason') or '', '_ts': r.get('banned_at') or ''})
    for r in fp_rows:
        ban_all.append({'kind': '端末特徴(fp)', 'ident': _short(r['fp']), 'who': '', 'url': None,
                        'rk': 'fp', 'k1': r['fp'], 'k2': '',
                        'reason': r.get('reason') or '', '_ts': r.get('banned_at') or ''})
    ban_all.sort(key=lambda x: x['_ts'], reverse=True)
    for b in ban_all:
        b['banned_at'] = _to_jst_string(b.pop('_ts'))
    for r in ip_rows:   # 古いIP単独BANは日時を持たないので末尾にまとめる
        ban_all.append({'kind': 'IP', 'ident': r['ip_address'], 'who': '', 'url': None,
                        'rk': 'ip', 'k1': r['ip_address'], 'k2': '',
                        'reason': '', 'banned_at': ''})
    return shadow_all, ban_all


@app.get('/admin')
async def admin_dashboard(request: Request):
    if not can_access_dashboard(request):
        if _is_admin_host(request) and not is_member_logged_in(request):
            return RedirectResponse(url='/login', status_code=303)
        return error_page("権限がありません。", 403)

    status = request.query_params.get('status', 'open')
    if status not in ('open', 'resolved', 'rejected'):
        status = 'open'

    reports = await execute_query(
        "SELECT r.*, u.username AS reporter_name, u.public_id AS reporter_public_id "
        "FROM reports r LEFT JOIN users u ON u.id = r.reporter_id "
        "WHERE r.status = ? ORDER BY r.created_at DESC LIMIT 200",
        [status]
    ) or []
    for r in reports:
        r['reason_label'] = REPORT_REASONS.get(r.get('reason'), r.get('reason'))
        r['created_at'] = _to_jst_string(r.get('created_at'))

        # レス通報は target_id が replies.id なので、管理画面から該当スレッドの該当レスへ
        # ジャンプできるよう、所属スレッドIDとスレッド内の通し番号(#post-N用)を解決しておく。
        if r.get('target_type') == 'reply':
            r['reply_thread_id'] = None
            r['reply_post_num'] = None
            r['reply_content'] = None
            r['reply_author'] = None
            r['reply_poster_public_id'] = None
            try:
                reply_id = int(r.get('target_id'))
            except (TypeError, ValueError):
                reply_id = None
            if reply_id:
                reply_res = await execute_query(
                    "SELECT thread_id, content, author, poster_public_id, post_num FROM replies WHERE id = ?",
                    [reply_id]
                )
                if reply_res:
                    reply_row = reply_res[0]
                    r_thread_id = reply_row['thread_id']
                    r['reply_thread_id'] = r_thread_id
                    r['reply_post_num'] = reply_row.get('post_num')
                    if r['reply_post_num'] is None:        # 未採番のときだけ数える
                        pos_res = await execute_query(
                            "SELECT COUNT(*) AS cnt FROM replies WHERE thread_id = ? AND id <= ?",
                            [r_thread_id, reply_id]
                        )
                        r['reply_post_num'] = pos_res[0]['cnt'] if pos_res else None
                    r['reply_content'] = reply_row.get('content')
                    r['reply_author'] = reply_row.get('author')
                    r['reply_poster_public_id'] = reply_row.get('poster_public_id')

        # 取引所の商品通報は target_id が market_items.id なので、管理画面から
        # 何の商品が通報されたのか(商品名・価格・出品者・状態)を即座に確認し、
        # 商品ページへ飛べるように解決しておく。
        if r.get('target_type') == 'market_item':
            r['market_item_id'] = None
            r['market_item_title'] = None
            r['market_item_price'] = None
            r['market_item_status'] = None
            r['market_item_type'] = None
            r['market_item_official'] = False
            r['market_item_seller'] = None
            r['market_item_image'] = None
            try:
                reported_item_id = int(r.get('target_id'))
            except (TypeError, ValueError):
                reported_item_id = None
            if reported_item_id:
                try:
                    reported_item = await market_service.get_item(reported_item_id)
                except Exception as me:
                    print(f"通報商品の取得エラー(item={reported_item_id}): {me}")
                    reported_item = None
                if reported_item:
                    r['market_item_id'] = reported_item['id']
                    r['market_item_title'] = reported_item['title']
                    r['market_item_price'] = reported_item['price']
                    r['market_item_status'] = reported_item['status']
                    r['market_item_type'] = market_service.ITEM_TYPE_LABELS.get(
                        reported_item['item_type'], reported_item['item_type']
                    )
                    r['market_item_official'] = bool(reported_item['is_official'])
                    r['market_item_seller'] = reported_item['seller_name']
                    r['market_item_image'] = reported_item.get('image_url')

    open_count_res = await execute_query("SELECT COUNT(*) AS cnt FROM reports WHERE status = 'open'")

    # 非表示中のレスに印を付ける(通報カードで「復元」を出すため)
    try:
        rep_ids = [int(r['target_id']) for r in reports
                   if r.get('target_type') == 'reply' and str(r.get('target_id') or '').isdigit()]
        hidden_now = set()
        if rep_ids:
            ph = ",".join("?" * len(rep_ids))
            hidden_now = {x['reply_id'] for x in (await execute_query(
                f"SELECT reply_id FROM hidden_replies WHERE reply_id IN ({ph})", rep_ids) or [])}
        for r in reports:
            r['reply_hidden'] = (r.get('target_type') == 'reply'
                                 and str(r.get('target_id') or '').isdigit()
                                 and int(r['target_id']) in hidden_now)
    except Exception as e:
        print(f"非表示状態の取得エラー: {e}")

    # 治安維持部からの推薦(未判断を先頭に、判断済みは直近だけ)
    try:
        proposals = await execute_query(
            "SELECT * FROM mod_proposals ORDER BY (status = 'pending') DESC, id DESC LIMIT 60") or []
    except Exception as e:
        print(f"推薦一覧の取得エラー: {e}")
        proposals = []

    async def _describe_proposal(pr):
        pr['action_label'] = PROPOSAL_ACTIONS.get(pr.get('action'), pr.get('action'))
        pr['created_at'] = _to_jst_string(pr.get('created_at'))
        pr['decided_at'] = _to_jst_string(pr.get('decided_at'))
        pr['target_label'], pr['target_url'], pr['target_excerpt'] = await _describe_target(
            pr.get('target_type'), pr.get('target_id'))
    if proposals:
        await asyncio.gather(*[_describe_proposal(pr) for pr in proposals])
    proposal_pending = sum(1 for pr in proposals if pr.get('status') == 'pending')

    # 治安維持部がかけた有効なサイレントBAN(管理者のみ。1回の操作でかかった分を1件にまとめる)
    dev_shadows = []
    if can_moderate_from_dashboard(request):
        try:
            rows = await execute_query(
                "SELECT shadow_key, reason, banned_at, expires_at FROM shadow_bans "
                "WHERE (reason LIKE 'dash|dev|%' OR reason LIKE 'cascade:dash|dev|%') "
                "AND expires_at IS NOT NULL AND expires_at > ? ORDER BY banned_at DESC LIMIT 300",
                [datetime.utcnow().isoformat()]) or []
            groups = {}
            for row in rows:
                reason = row.get('reason') or ''
                base = reason[len('cascade:'):] if reason.startswith('cascade:') else reason
                g = groups.setdefault(base, {'group': base, 'keys': [], 'banned_at': row.get('banned_at'),
                                             'expires_at': row.get('expires_at')})
                g['keys'].append(row['shadow_key'])
                if (row.get('banned_at') or '') < (g['banned_at'] or ''):
                    g['banned_at'] = row['banned_at']
                if (row.get('expires_at') or '') > (g['expires_at'] or ''):
                    g['expires_at'] = row['expires_at']
            dev_shadows = list(groups.values())

            async def _fill_shadow(g):
                parts = g['group'].split('|')
                g['by'] = parts[2] if len(parts) > 2 else '不明'
                tt, _, tid = (parts[3] if len(parts) > 3 else '').partition('=')
                g['target_label'], g['target_url'], g['target_excerpt'] = await _describe_target(tt, tid)
                g['days'] = parts[4].rstrip('d') if len(parts) > 4 else ''
                kinds = {'t': 'cookie', 'd': '端末', 'm': '会員'}
                n = {}
                for k in g['keys']:
                    n[kinds.get(k[:1], '?')] = n.get(kinds.get(k[:1], '?'), 0) + 1
                g['key_summary'] = ' / '.join(f"{k}{v}件" for k, v in n.items())
                g['banned_at'] = _to_jst_string(g['banned_at'])
                g['expires_at'] = _to_jst_string(g['expires_at'])
            if dev_shadows:
                await asyncio.gather(*[_fill_shadow(g) for g in dev_shadows])
        except Exception as e:
            print(f"治安維持部のサイレントBAN一覧の取得エラー: {e}")
            dev_shadows = []

    # 有効なサイレントBAN全件と、BAN全件の一覧(管理者のみ)
    shadow_all, ban_all = [], []
    if can_moderate_from_dashboard(request):
        try:
            shadow_all, ban_all = await _build_ban_lists()
        except Exception as e:
            print(f"BAN一覧の作成エラー: {e}")

    # 非表示中のレス一覧(管理者のみ。原文を見て、復元か完全削除かを判断する)
    hidden_list = []
    if can_moderate_from_dashboard(request):
        try:
            hidden_list = await execute_query(
                "SELECT h.reply_id, h.author, h.content, h.hidden_by, h.hidden_at, h.image_url, r.thread_id "
                "FROM hidden_replies h LEFT JOIN replies r ON r.id = h.reply_id "
                "ORDER BY h.hidden_at DESC LIMIT 100") or []
            for h in hidden_list:
                h['hidden_at'] = _to_jst_string(h.get('hidden_at'))
        except Exception as e:
            print(f"非表示レス一覧の取得エラー: {e}")

    try:
        trend = await execute_query(
            "SELECT substr(created_at, 1, 10) AS day, "
            "COUNT(*) AS pv, COUNT(DISTINCT visitor_token) AS uniques "
            "FROM page_views WHERE created_at >= datetime('now', '-14 days') "
            "GROUP BY day ORDER BY day ASC"
        ) or []

        summary_res = await execute_query(
            "SELECT COUNT(*) AS pv, COUNT(DISTINCT visitor_token) AS uniques "
            "FROM page_views WHERE created_at >= datetime('now', '-7 days')"
        )
        summary = summary_res[0] if summary_res else {'pv': 0, 'uniques': 0}

        popular_threads = await execute_query(
            "SELECT pv.thread_id AS thread_id, COUNT(*) AS views, t.title AS title "
            "FROM page_views pv JOIN threads t ON t.id = pv.thread_id "
            "WHERE pv.thread_id IS NOT NULL AND pv.created_at >= datetime('now', '-7 days') "
            "GROUP BY pv.thread_id ORDER BY views DESC LIMIT 10"
        ) or []

        referrers = await execute_query(
            "SELECT CASE WHEN referrer_host IS NULL OR referrer_host = '' THEN '(direct / 直接アクセス)' "
            "ELSE referrer_host END AS host, COUNT(*) AS cnt "
            "FROM page_views WHERE created_at >= datetime('now', '-7 days') "
            "GROUP BY host ORDER BY cnt DESC LIMIT 10"
        ) or []

        devices = await execute_query(
            "SELECT device, COUNT(*) AS cnt FROM page_views "
            "WHERE created_at >= datetime('now', '-7 days') GROUP BY device ORDER BY cnt DESC"
        ) or []

        browsers = await execute_query(
            "SELECT browser, COUNT(*) AS cnt FROM page_views "
            "WHERE created_at >= datetime('now', '-7 days') GROUP BY browser ORDER BY cnt DESC"
        ) or []
    except Exception as e:
        print(f"アクセス解析集計エラー: {e}")
        trend, summary, popular_threads, referrers, devices, browsers = [], {'pv': 0, 'uniques': 0}, [], [], [], []

    def _with_pct(rows, key='cnt'):
        total = sum(r.get(key, 0) or 0 for r in rows) or 1
        for r in rows:
            r['pct'] = round((r.get(key, 0) or 0) * 100 / total, 1)
        return rows

    _admin_resp = templates.TemplateResponse(request, 'admin.html', {
        'main_url': MAIN_ORIGIN if _is_admin_host(request) else '',
        'reports': reports,
        'status': status,
        'open_count': open_count_res[0]['cnt'] if open_count_res else 0,
        'is_admin': request.session.get('staff_role') == 'admin',   # DBへのリンク(admin専用)
        'can_moderate': can_moderate_from_dashboard(request),       # 削除・BANボタン
        'can_uam': request.session.get('staff_role') in CF_UAM_ROLES,  # Under Attackモード
        'staff_role': request.session.get('staff_role'),
        'proposals': proposals,
        'proposal_pending': proposal_pending,
        'hidden_list': hidden_list,
        'dev_shadows': dev_shadows,
        'shadow_all': shadow_all,
        'ban_all': ban_all,
        'dev_shadow_days': DEV_SHADOW_DAYS,
        'trend': trend,
        'summary': summary,
        'popular_threads': popular_threads,
        'referrers': _with_pct(referrers),
        'devices': _with_pct(devices),
        'browsers': _with_pct(browsers),
    })
    return _admin_rewrite_main_links(_admin_resp, request)


# 旧URL（ブックマーク・過去のリンク対策として残しておく）
@app.get('/admin/reports')
async def admin_reports(request: Request):
    qs = request.url.query
    return RedirectResponse(url=('/admin' + (f'?{qs}' if qs else '')), status_code=301)


@app.get('/admin/analytics')
async def admin_analytics(request: Request):
    return RedirectResponse(url='/admin', status_code=301)


@app.post('/api/admin/thread/{thread_id}/delete')
async def api_admin_delete_thread(request: Request, thread_id: int):
    """管理画面(通報一覧)から直接スレッドを削除するためのAPI。既存の
    /thread/{id}/delete_thread と異なりリダイレクトせずJSONを返す。"""
    if not can_moderate_from_dashboard(request):
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    try:
        await _remove_thread_with_points(thread_id)
    except Exception as e:
        print(f"スレッド削除エラー(admin): {e}")
        return json_resp({"success": False, "error": "削除に失敗しました。"}, 500)
    return json_resp({"success": True})


@app.post('/api/admin/reply/{reply_id}/delete')
async def api_admin_delete_reply(request: Request, reply_id: int):
    """管理画面(通報一覧)から直接レスを削除(あぼーん化)するためのAPI。
    既存の /thread/{tid}/delete/{rid} と異なりthread_idを必要とせず、
    リダイレクトせずJSONを返す。"""
    if not can_moderate_from_dashboard(request):
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    try:
        await _abone_reply(reply_id, ADMIN_DELETED_TEXT)
    except Exception as e:
        print(f"レス削除エラー(admin): {e}")
        return json_resp({"success": False, "error": "削除に失敗しました。"}, 500)
    return json_resp({"success": True})


# ---------------------------------------------------------------------
# 管理ダッシュボードの対応(BAN / 削除 / サイレントBAN)の共通処理。
#   管理者が直接実行する場合と、治安維持部の推薦を管理者が承認して実行する場合で、同じ関数を使う。
#   どれも「対象の特定」はサーバー側でIDから行い、クライアントが送った値は信用しない。
#   戻り値は (成功したか, エラーメッセージ, HTTPステータス)。
# ---------------------------------------------------------------------
SHADOW_DAYS_CHOICES = (1, 3, 7, 14, 30)
# 治安維持部が自分の判断で直接かけられるサイレントBAN: 期間は固定(1日)。選ばせない。
# かけた内容は管理ダッシュボードの「治安維持部のサイレントBAN」で管理者が確認・解除できる。
# 乱用(まとめて大量にかける)を防ぐため、1人あたり直近24時間の件数にも上限を設ける。
DEV_SHADOW_DAYS = 1
DEV_SHADOW_DAILY_LIMIT = 20
_MOD_TYPES = ('reply', 'thread', 'user', 'dm')


async def _mod_ban(target_type: str, target_id: str):
    """通報対象の投稿者/スレ主/ユーザーをBANする。
      reply … 投稿者(会員→アカウント削除 / ゲスト→強力BAN)。レス自体もBAN表示に置き換える
      thread … スレ主(同上)。スレの中身は全て消え、BAN済みスレとして残る
      user/dm … 会員(target_id は public_id)のアカウントを削除
    スタッフアカウントは BAN できない。"""
    if target_type == 'reply':
        try:
            reply_id = int(target_id)
        except ValueError:
            return False, "BAN対象が不正です。", 400
        rows = await execute_query(
            "SELECT ip_address, poster_public_id, visitor_token, visitor_dev, device_hash, fp "
            "FROM replies WHERE id = ?", [reply_id])
        if not rows:
            return False, "対象のレスが見つかりません。", 404
        r = rows[0]
        outcome = await ban_target(
            r.get('poster_public_id'), r.get('ip_address'), r.get('visitor_token'), f'reply_id={reply_id}',
            r.get('visitor_dev'), r.get('device_hash'), r.get('fp'))
        if outcome == 'protected':
            return False, "スタッフアカウントはBAN(削除)できません。", 403
        await _abone_reply(reply_id, ADMIN_BANNED_TEXT)
        return True, "", 200
    if target_type == 'thread':
        try:
            thread_id = int(target_id)
        except ValueError:
            return False, "BAN対象が不正です。", 400
        outcome = await _ban_thread_owner_core(thread_id)
        if outcome == 'not_found':
            return False, "対象のスレッドが見つかりません。", 404
        if outcome == 'protected':
            return False, "スタッフアカウントはBAN(削除)できません。", 403
        return True, "", 200
    if target_type in ('user', 'dm'):
        exists = await execute_query("SELECT id FROM users WHERE public_id = ?", [target_id])
        if not exists:
            return False, "そのアカウントは既に存在しません(削除済みの可能性があります)。", 404
        outcome = await ban_target(target_id, None, None, f'report:{target_type}')
        if outcome == 'protected':
            return False, "スタッフアカウントはBAN(削除)できません。", 403
        return True, "", 200
    return False, "BAN対象が不正です。", 400


async def _mod_delete(target_type: str, target_id: str):
    """レス・スレッドの削除(治安維持部の推薦を承認したときに使う)。"""
    try:
        tid = int(target_id)
    except ValueError:
        return False, "削除対象が不正です。", 400
    if target_type == 'reply':
        if not await _abone_reply(tid, ADMIN_DELETED_TEXT):
            return False, "対象のレスが見つかりません。", 404
        return True, "", 200
    if target_type == 'thread':
        if not await execute_query("SELECT id FROM threads WHERE id = ?", [tid]):
            return False, "対象のスレッドが見つかりません。", 404
        await _remove_thread_with_points(tid)
        return True, "", 200
    return False, "削除対象が不正です。", 400


async def _member_shadow_keys(public_id):
    if not public_id or public_id in ('STAFF', '???'):
        return 'not_found', []
    res = await execute_query("SELECT role FROM users WHERE public_id = ?", [public_id])
    if not res:
        return 'not_found', []
    if (res[0].get('role') or 'user') != 'user':
        return 'protected', []
    return 'ok', [f'm:{public_id}']


async def _mod_shadow(target_type: str, target_id: str, days: int, by_role: str = 'admin', by_name: str = ''):
    """期限つきサイレントBAN。書き込みは本人にだけ投稿できたように見え、実際は保存・配信されない。
    ・reply … そのレスの投稿者(cookie2本 + 会員ID)。連鎖BANも期限つきで付く
    ・thread / user / dm … 会員ID
    ・すでに無期限のサイレントBANが付いている識別子は、期限つきで上書きしない(解除してしまうのを防ぐ)"""
    if days not in SHADOW_DAYS_CHOICES:
        return False, "期間が不正です。", 400
    if target_type == 'reply':
        try:
            rid = int(target_id)
        except ValueError:
            return False, "対象が不正です。", 400
        status, keys = await _shadow_target_keys(rid)
        if status is None:
            return False, "対象のレスが見つかりません。", 404
    elif target_type == 'thread':
        try:
            tid = int(target_id)
        except ValueError:
            return False, "対象が不正です。", 400
        rows = await execute_query("SELECT user_id FROM threads WHERE id = ?", [tid])
        if not rows:
            return False, "対象のスレッドが見つかりません。", 404
        status, keys = await _member_shadow_keys(rows[0].get('user_id'))
    elif target_type in ('user', 'dm'):
        status, keys = await _member_shadow_keys(target_id)
        if status == 'not_found':
            return False, "そのアカウントは存在しません。", 404
    else:
        return False, "対象が不正です。", 400
    if status == 'protected':
        return False, "スタッフはサイレントBANできません。", 403
    if status == 'not_found' or not keys:
        return False, "識別できる情報がなく、サイレントBANできません。", 409

    ph = ",".join("?" * len(keys))
    perm = await execute_query(
        f"SELECT shadow_key FROM shadow_bans WHERE shadow_key IN ({ph}) AND expires_at IS NULL", keys) or []
    permanent = {r['shadow_key'] for r in perm}
    keys = [k for k in keys if k not in permanent]
    if not keys:
        return False, "既に無期限のサイレントBAN中です。", 409
    # 理由の形式: dash|かけた人のロール|かけた人の名前|対象の種類=ID|期間 (管理画面が読み取る。連鎖分は先頭に cascade: が付く)
    await _shadow_add(keys, f'dash|{by_role}|{by_name}|{target_type}={target_id}|{days}d', days=days, cascade=True)
    return True, "", 200


async def _run_mod_action(action: str, target_type: str, target_id: str, days=None):
    if action == 'ban':
        return await _mod_ban(target_type, target_id)
    if action == 'delete':
        return await _mod_delete(target_type, target_id)
    if action == 'shadow':
        return await _mod_shadow(target_type, target_id, int(days or 0))
    return False, "不明な操作です。", 400


async def _resolve_report(report_id, actor_id):
    """通報を「対応済み」にする(失敗しても本体の処理は成功扱い)。"""
    if not report_id:
        return
    try:
        await execute_query(
            "UPDATE reports SET status = 'resolved', handled_by = ?, handled_at = datetime('now') WHERE id = ?",
            [actor_id, int(report_id)])
    except Exception as e:
        print(f"通報の対応済み更新エラー: {e}")


def _actor(request: Request) -> str:
    return request.session.get('staff_name') or str(request.session.get('member_id') or '?')


@app.post('/api/admin/ban')
async def api_admin_ban(request: Request):
    """管理画面から通報対象をBANする。body: {target_type: 'reply'|'thread'|'user'|'dm', target_id}"""
    if not can_moderate_from_dashboard(request):
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    body = await get_json_silent(request) or {}
    target_type = (body.get('target_type') or '').strip()
    target_id = str(body.get('target_id') or '').strip()
    if target_type not in _MOD_TYPES or not target_id:
        return json_resp({"success": False, "error": "BAN対象が不正です。"}, 400)
    try:
        ok, msg, code = await _mod_ban(target_type, target_id)
    except Exception as e:
        print(f"BANエラー(admin): {e}")
        return json_resp({"success": False, "error": "BANに失敗しました。"}, 500)
    if not ok:
        return json_resp({"success": False, "error": msg}, code)
    print(f"[ダッシュボードBAN] by={_actor(request)} type={target_type} id={target_id}")
    return json_resp({"success": True})


@app.post('/api/admin/shadow_ban')
async def api_admin_shadow_ban(request: Request):
    """期限つきサイレントBAN。body: {target_type, target_id, days: 1|3|7|14|30}
    ・管理者 … 期間を選べる
    ・治安維持部 … 期間は DEV_SHADOW_DAYS(1日)に固定(送られた days は無視)。直近24時間の件数にも上限がある"""
    role = request.session.get('staff_role')
    moderator = can_moderate_from_dashboard(request)
    if not moderator and role != 'dev':
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    body = await get_json_silent(request) or {}
    target_type = (body.get('target_type') or '').strip()
    target_id = str(body.get('target_id') or '').strip()
    if target_type not in _MOD_TYPES or not target_id or '|' in target_id:
        return json_resp({"success": False, "error": "対象が不正です。"}, 400)
    actor = _actor(request)
    if moderator:
        try:
            days = int(body.get('days') or 0)
        except (TypeError, ValueError):
            days = 0
    else:
        days = DEV_SHADOW_DAYS
        prefix = f'dash|dev|{actor}|'
        cutoff = (datetime.utcnow() - timedelta(days=1)).isoformat()
        used = await execute_query(
            "SELECT COUNT(DISTINCT reason) AS c FROM shadow_bans "
            "WHERE substr(reason, 1, ?) = ? AND banned_at > ?", [len(prefix), prefix, cutoff])
        if used and (used[0].get('c') or 0) >= DEV_SHADOW_DAILY_LIMIT:
            return json_resp({"success": False, "error": f"1日にかけられるサイレントBANの上限({DEV_SHADOW_DAILY_LIMIT}件)に達しました。"}, 429)
    try:
        ok, msg, code = await _mod_shadow(target_type, target_id, days, by_role=role or 'admin', by_name=actor)
    except Exception as e:
        print(f"サイレントBANエラー(admin): {e}")
        return json_resp({"success": False, "error": "サイレントBANに失敗しました。"}, 500)
    if not ok:
        return json_resp({"success": False, "error": msg}, code)
    print(f"[ダッシュボードサイレントBAN] by={role}:{actor} type={target_type} id={target_id} days={days}")
    return json_resp({"success": True, "days": days})


@app.post('/api/admin/shadow_release')
async def api_admin_shadow_release(request: Request):
    """治安維持部がかけたサイレントBANを、管理者が解除する(1回の操作でかかった分をまとめて解除)。
    body: {group: 画面に出ている識別子}"""
    if not can_moderate_from_dashboard(request):
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    body = await get_json_silent(request) or {}
    group = str(body.get('group') or '')
    if not group.startswith('dash|') or len(group) > 200:
        return json_resp({"success": False, "error": "対象が不正です。"}, 400)
    reasons = [group, f'cascade:{group}']
    rows = await execute_query(
        "SELECT banned_at, expires_at FROM shadow_bans WHERE reason IN (?, ?)", reasons) or []
    if not rows:
        return json_resp({"success": False, "error": "既に解除されたか、期限が切れています。"}, 404)
    first = min(r.get('banned_at') or '' for r in rows)
    last = max(r.get('expires_at') or '' for r in rows)
    await execute_query("DELETE FROM shadow_bans WHERE reason IN (?, ?)", reasons)
    # BAN中に別のcookieなどが自動で紐づいた分('linked')も、同じ期限のものは一緒に解除する
    if last:
        await execute_query(
            "DELETE FROM shadow_bans WHERE reason = 'linked' AND expires_at = ? AND banned_at >= ?", [last, first])
    _SHADOW_CACHE.clear()
    print(f"[サイレントBAN解除] by={_actor(request)} group={group}")
    return json_resp({"success": True})


@app.post('/api/admin/shadow_release_key')
async def api_admin_shadow_release_key(request: Request):
    """サイレントBANを1件(識別子単位)解除する。body: {key: 't:...' | 'd:...' | 'm:...'}"""
    if not can_moderate_from_dashboard(request):
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    body = await get_json_silent(request) or {}
    key = str(body.get('key') or '')
    if key[:2] not in ('t:', 'd:', 'm:') or len(key) > 200:
        return json_resp({"success": False, "error": "対象が不正です。"}, 400)
    if not await execute_query("SELECT 1 FROM shadow_bans WHERE shadow_key = ?", [key]):
        return json_resp({"success": False, "error": "既に解除されたか、期限が切れています。"}, 404)
    await execute_query("DELETE FROM shadow_bans WHERE shadow_key = ?", [key])
    _SHADOW_CACHE.clear()
    print(f"[サイレントBAN個別解除] by={_actor(request)} key={key[:12]}")
    return json_resp({"success": True})


@app.get('/api/admin/server_stats')
async def api_admin_server_stats(request: Request):
    """管理画面「サーバー状態」用。ダッシュボードに入れる役職のみ。
    取得は sysmon 側で数秒キャッシュされるので、何人が開いても実際に読むのは数秒に1回。
    IPアドレスやポートを含む詳細(detail)は admin にだけ返す。"""
    if not can_access_dashboard(request):
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    try:
        data = await sysmon.collect()
        if request.session.get('staff_role') == 'admin':
            data = {**data, 'detail': await sysmon.collect_detail()}
    except Exception as e:
        print(f"サーバー状態の取得エラー: {e}")
        return json_resp({"success": False, "error": "取得に失敗しました。"}, 500)
    resp = json_resp({"success": True, **data})
    resp.headers['Cache-Control'] = 'no-store'
    return resp


# ---------------------------------------------------------------------
# 運営メンバー(在席の確認 / 任命・解任)
#   一覧はダッシュボードに入れる役職が見られる。任命・解任は admin のみで、毎回パスワードを確認する。
#   admin の任命・解任はここではできない(乗っ取られたときに管理者を入れ替えられないように)。
# ---------------------------------------------------------------------
STAFF_ROLE_LABELS = {
    'admin': '管理人', 'sub_admin': '副管理者', 'pr': '公式広報', 'proposal': '提案収集長',
    'log': 'まとめ・ログ編纂係', 'patrol': '巡回警備', 'dev': '治安維持部',
}
STAFF_ASSIGNABLE_ROLES = [k for k in STAFF_ROLE_LABELS if k != 'admin']


def _staff_online_ids() -> set:
    now = time.time()
    ids = {uid for uid, t in _staff_seen.items() if now - t <= STAFF_ONLINE_TTL}
    ids.update(dm_manager.connections.keys())      # DM画面を開いたまま
    for room in manager.presence.values():         # スレを開いたまま
        for who in room.values():
            if who and not who.get('guest') and str(who.get('id', '')).startswith('m:'):
                try:
                    ids.add(int(str(who['id'])[2:]))
                except ValueError:
                    pass
    return ids


@app.get('/api/admin/staff')
async def api_admin_staff_list(request: Request):
    if not can_access_dashboard(request):
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    staff = await _load_staff(force=True)
    online = _staff_online_ids()
    now = time.time()
    order = list(STAFF_ROLE_LABELS)
    members = []
    for uid, r in staff.items():
        seen = _staff_seen.get(uid)
        members.append({
            'username': r.get('username') or '', 'public_id': r.get('public_id') or '',
            'role': r['role'], 'role_label': STAFF_ROLE_LABELS.get(r['role'], r['role']),
            'online': uid in online,
            'seen_ago': int(now - seen) if seen else None,
        })
    members.sort(key=lambda m: (not m['online'],
                                order.index(m['role']) if m['role'] in order else len(order),
                                m['username'].lower()))
    resp = json_resp({"success": True, "members": members})
    resp.headers['Cache-Control'] = 'no-store'
    return resp


async def _staff_target(value: str):
    """ユーザー名の完全一致を優先し、無ければ公開IDで探す。"""
    for col in ('username', 'public_id'):
        res = await execute_query(f"SELECT id, username, public_id, role FROM users WHERE {col} = ?", [value])
        if res:
            return res[0]
    return None


@app.get('/api/admin/staff/lookup')
async def api_admin_staff_lookup(request: Request):
    if request.session.get('staff_role') != 'admin':
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    u = await _staff_target((request.query_params.get('q') or '').strip()[:40])
    if not u:
        return json_resp({"success": False, "error": "そのユーザー名・IDの会員はいません。"}, 404)
    role = u.get('role') or 'user'
    return json_resp({"success": True, "username": u['username'], "public_id": u.get('public_id') or '',
                      "role": role, "role_label": STAFF_ROLE_LABELS.get(role, '一般会員')})


@app.post('/api/admin/staff/role')
async def api_admin_staff_set_role(request: Request):
    """body: {public_id, role(解任は 'user'), password(操作する admin 本人のもの)}"""
    if request.session.get('staff_role') != 'admin':
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    body = await get_json_silent(request) or {}
    public_id = str(body.get('public_id') or '').strip()
    role = str(body.get('role') or '').strip()
    password = str(body.get('password') or '')
    if not public_id or (role != 'user' and role not in STAFF_ASSIGNABLE_ROLES):
        return json_resp({"success": False, "error": "指定が不正です。"}, 400)

    # 本人確認。失敗が続いたらログインと同じ仕組みで一時ロックする
    ip = get_client_ip(request)
    fail_key = f"staffpw:{request.session.get('staff_id')}"
    locked = _login_locked(fail_key, ip)
    if locked:
        return json_resp({"success": False, "error": f"失敗が続いたため、{locked // 60 + 1}分ほど待ってください。"}, 429)
    if not await _admin_db_verify_pw(request, password):
        _login_failed(fail_key, ip)
        return json_resp({"success": False, "error": "パスワードが違います。"}, 403)
    _LOGIN_FAILS.pop(_login_keys(fail_key, ip)[0], None)

    res = await execute_query("SELECT id, username, role FROM users WHERE public_id = ?", [public_id])
    if not res:
        return json_resp({"success": False, "error": "その会員は見つかりません。"}, 404)
    target = res[0]
    before = target.get('role') or 'user'
    if before == 'admin':
        return json_resp({"success": False, "error": "管理人の役職は、この画面では変えられません。"}, 400)
    if before == role:
        return json_resp({"success": False, "error": "すでにその状態です。"}, 400)

    await execute_query(
        "UPDATE users SET role = ? WHERE id = ? AND COALESCE(role, '') != 'admin'", [role, target['id']])
    check = await execute_query("SELECT role FROM users WHERE id = ?", [target['id']])
    if not check or check[0].get('role') != role:
        return json_resp({"success": False, "error": "保存に失敗しました。"}, 500)
    await _load_staff(force=True)
    print(f"[役職変更] by={_actor(request)} target={target['username']}(id={target['id']}) {before} -> {role}")
    return json_resp({"success": True, "username": target['username']})


@app.get('/api/admin/dm_image_pause')
async def api_admin_dm_image_pause_get(request: Request):
    """画像アップロードの緊急停止の状態を返す(時刻はUTC)。"""
    if request.session.get('staff_role') not in DM_IMAGE_PAUSE_ROLES:
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    rows = await execute_query(
        "SELECT is_on, reason, updated_by, updated_at FROM admin_switches WHERE switch_key = ?",
        [DM_IMAGE_PAUSE_KEY]) or []
    r = rows[0] if rows else {}
    return json_resp({
        "success": True, "paused": bool(r.get('is_on')), "reason": r.get('reason') or '',
        "updated_by": r.get('updated_by') or '', "updated_at": r.get('updated_at') or '',
    })


@app.post('/api/admin/dm_image_pause')
async def api_admin_dm_image_pause_set(request: Request):
    """画像アップロードの緊急停止を切り替える(DM・グループ共通)。body: {paused: true|false, reason?: 文字列}"""
    if request.session.get('staff_role') not in DM_IMAGE_PAUSE_ROLES:
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    body = await get_json_silent(request) or {}
    paused = body.get('paused')
    if not isinstance(paused, bool):
        return json_resp({"success": False, "error": "paused は true か false で指定してください。"}, 400)
    reason = str(body.get('reason') or '').strip()[:200]
    actor = _actor(request)
    if not await _dm_image_set_pause(paused, actor, reason):
        return json_resp({"success": False, "error": "切り替えに失敗しました。"}, 500)
    print(f"[画像アップロード緊急停止] by={actor} paused={paused} reason={reason}")
    return json_resp({"success": True, "paused": paused})


# ---------------------------------------------------------------------
# Cloudflare の Under Attack モード切り替え(管理者・副管理者・治安維持部)
#   .env に CF_API_TOKEN(権限: ゾーン > ゾーン設定 > 編集、対象ゾーンは talk-ch.com のみ)と
#   CF_ZONE_ID を入れると使える。トークンはサーバーの中だけで使い、ブラウザには返さない。
#   状態は毎回 Cloudflare に問い合わせる(Cloudflare側の画面で切り替えた場合もそのまま反映される)。
# ---------------------------------------------------------------------
CF_API_TOKEN = os.environ.get('CF_API_TOKEN', '').strip()
CF_ZONE_ID = os.environ.get('CF_ZONE_ID', '').strip()
CF_UAM_ROLES = ['admin', 'sub_admin', 'dev']     # 切り替えられる役職
CF_UAM_KEY = 'cf_under_attack'                   # admin_switches: 最後に操作した人・理由
CF_UAM_PREV_KEY = 'cf_under_attack_prev'         # admin_switches: ONにする前のセキュリティレベル
CF_UAM_COOLDOWN = 20                             # 連打防止(秒)
_CF_LEVELS = ('off', 'essentially_off', 'low', 'medium', 'high')
_cf_uam_lock = asyncio.Lock()
_cf_uam_last_change = 0.0


async def _cf_security_level(value: str | None = None):
    """value が None なら現在値の取得、指定があれば変更。戻り値は (レベル, エラー文)。"""
    if not CF_API_TOKEN or not re.fullmatch(r'[0-9a-f]{32}', CF_ZONE_ID):
        return None, "サーバーの .env に CF_API_TOKEN と CF_ZONE_ID が設定されていません。"
    url = f"https://api.cloudflare.com/client/v4/zones/{CF_ZONE_ID}/settings/security_level"
    headers = {'Authorization': f'Bearer {CF_API_TOKEN}'}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            if value is None:
                res = await client.get(url, headers=headers)
            else:
                res = await client.patch(url, headers=headers, json={'value': value})
        data = res.json()
        if res.status_code == 200 and data.get('success'):
            return data['result']['value'], ""
        print(f"Cloudflare APIエラー: status={res.status_code} errors={data.get('errors')}")
        if res.status_code in (401, 403):
            return None, "Cloudflareに拒否されました。APIトークンの権限と対象ゾーンを確認してください。"
        return None, f"Cloudflareがエラーを返しました(HTTP {res.status_code})。"
    except Exception as e:
        print(f"Cloudflare API通信エラー: {type(e).__name__}: {e}")
        return None, "Cloudflareとの通信に失敗しました。"


async def _cf_switch_save(key: str, on: bool, reason: str, by: str) -> None:
    conn = await _get_db_conn()
    async with _db_lock:
        try:
            await conn.execute(
                "INSERT OR REPLACE INTO admin_switches (switch_key, is_on, reason, updated_by, updated_at) "
                "VALUES (?, ?, ?, ?, datetime('now'))",
                [key, 1 if on else 0, reason, by])
            await conn.commit()
        except Exception as e:
            try:
                await conn.rollback()
            except Exception:
                pass
            print(f"Under Attackモードの操作記録エラー: {e}")


@app.get('/api/admin/under_attack')
async def api_admin_under_attack_get(request: Request):
    if request.session.get('staff_role') not in CF_UAM_ROLES:
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    level, err = await _cf_security_level()
    if level is None:
        return json_resp({"success": False, "error": err}, 502)
    rows = await execute_query(
        "SELECT is_on, reason, updated_by, updated_at FROM admin_switches WHERE switch_key = ?",
        [CF_UAM_KEY]) or []
    r = rows[0] if rows else {}
    resp = json_resp({
        "success": True, "on": level == 'under_attack',
        "last_on": bool(r.get('is_on')), "reason": r.get('reason') or '',
        "updated_by": r.get('updated_by') or '', "updated_at": r.get('updated_at') or '',
    })
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.post('/api/admin/under_attack')
async def api_admin_under_attack_set(request: Request):
    """body: {on: true|false, reason?: 文字列}"""
    global _cf_uam_last_change
    if request.session.get('staff_role') not in CF_UAM_ROLES:
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    body = await get_json_silent(request) or {}
    on = body.get('on')
    if not isinstance(on, bool):
        return json_resp({"success": False, "error": "on は true か false で指定してください。"}, 400)
    reason = str(body.get('reason') or '').strip()[:200]
    actor = _actor(request)

    async with _cf_uam_lock:
        wait = int(CF_UAM_COOLDOWN - (time.time() - _cf_uam_last_change))
        if wait > 0:
            return json_resp({"success": False, "error": f"切り替えた直後です。{wait}秒後にもう一度試してください。"}, 429)
        current, err = await _cf_security_level()
        if current is None:
            return json_resp({"success": False, "error": err}, 502)
        if (current == 'under_attack') == on:
            return json_resp({"success": True, "on": on, "changed": False})
        if on:
            target = 'under_attack'
        else:
            rows = await execute_query(
                "SELECT reason FROM admin_switches WHERE switch_key = ?", [CF_UAM_PREV_KEY]) or []
            prev = rows[0].get('reason') if rows else None
            target = prev if prev in _CF_LEVELS else 'medium'
        level, err = await _cf_security_level(target)
        if level is None:
            return json_resp({"success": False, "error": err}, 502)
        _cf_uam_last_change = time.time()
        if on:
            await _cf_switch_save(CF_UAM_PREV_KEY, False, current, actor)
        await _cf_switch_save(CF_UAM_KEY, on, reason, actor)

    print(f"[Under Attackモード] by={actor} role={request.session.get('staff_role')} on={on} reason={reason}")
    return json_resp({"success": True, "on": on, "changed": True})


_BAN_RELEASE_SQL = {
    'member': ("banned_members", "public_id = ?", 1),
    'token':  ("banned_tokens", "token = ?", 1),
    'fp':     ("banned_fps", "fp = ?", 1),
    'ip':     ("banned_ips", "ip_address = ?", 1),
    'device': ("banned_devices", "ip_key = ? AND device_hash = ?", 2),
}


@app.post('/api/admin/ban_release')
async def api_admin_ban_release(request: Request):
    """BANを1件(識別子単位)解除する。body: {kind: member|token|fp|ip|device, k1, k2}
    会員の記録を消しても、削除済みアカウントは戻らない。"""
    if not can_moderate_from_dashboard(request):
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    body = await get_json_silent(request) or {}
    kind = str(body.get('kind') or '')
    spec = _BAN_RELEASE_SQL.get(kind)
    k1, k2 = str(body.get('k1') or ''), str(body.get('k2') or '')
    if not spec or not k1 or len(k1) > 200 or len(k2) > 200 or (spec[2] == 2 and not k2):
        return json_resp({"success": False, "error": "対象が不正です。"}, 400)
    table, where, n = spec
    params = [k1] if n == 1 else [k1, k2]
    if not await execute_query(f"SELECT 1 FROM {table} WHERE {where}", params):
        return json_resp({"success": False, "error": "既に解除されています。"}, 404)
    await execute_query(f"DELETE FROM {table} WHERE {where}", params)
    _BANNED_IP_CACHE.clear()
    _BANNED_TOKEN_CACHE.clear()
    _BANNED_VISITOR_CACHE.clear()
    print(f"[BAN解除] by={_actor(request)} kind={kind} key={k1[:12]}")
    return json_resp({"success": True})


@app.post('/api/admin/hide')
async def api_admin_hide(request: Request):
    """レスを非表示にする(完全削除ではなく、管理者があとで復元・完全削除を選べる)。治安維持部も可。
    body: {reply_id}"""
    if not can_access_dashboard(request):
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    body = await get_json_silent(request) or {}
    try:
        reply_id = int(body.get('reply_id'))
    except (TypeError, ValueError):
        return json_resp({"success": False, "error": "対象が不正です。"}, 400)
    try:
        ok, msg, code = await _hide_reply(reply_id, _actor(request))
    except Exception as e:
        print(f"レス非表示エラー: {e}")
        return json_resp({"success": False, "error": "非表示に失敗しました。"}, 500)
    if not ok:
        return json_resp({"success": False, "error": msg}, code)
    print(f"[ダッシュボード非表示] by={_actor(request)} reply={reply_id}")
    return json_resp({"success": True})


@app.post('/api/admin/restore')
async def api_admin_restore(request: Request):
    """非表示にしたレスを元に戻す(管理者のみ)。body: {reply_id}"""
    if not can_moderate_from_dashboard(request):
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    body = await get_json_silent(request) or {}
    try:
        reply_id = int(body.get('reply_id'))
    except (TypeError, ValueError):
        return json_resp({"success": False, "error": "対象が不正です。"}, 400)
    try:
        ok, msg, code = await _restore_reply(reply_id)
    except Exception as e:
        print(f"レス復元エラー: {e}")
        return json_resp({"success": False, "error": "復元に失敗しました。"}, 500)
    if not ok:
        return json_resp({"success": False, "error": msg}, code)
    print(f"[ダッシュボード復元] by={_actor(request)} reply={reply_id}")
    return json_resp({"success": True})


# スレ内検索の結果から、選んだレスをまとめて非表示・削除する。
BULK_REPLY_MAX = 50             # 1回のリクエストで扱う件数
DEV_BULK_HIDE_DAILY_LIMIT = 150  # 治安維持部が24時間に非表示にできる件数(まとめて操作の乱用防止)


@app.post('/api/admin/replies/bulk')
async def api_admin_bulk_replies(request: Request):
    """body: {thread_id, action: 'hide'|'delete', reply_ids: [...]}
    非表示は治安維持部も可、削除は管理者のみ。スタッフの書き込みを扱えるのも管理者のみ。"""
    if not can_access_dashboard(request):
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    body = await get_json_silent(request) or {}
    action = body.get('action')
    if action not in ('hide', 'delete'):
        return json_resp({"success": False, "error": "操作が不正です。"}, 400)
    if action == 'delete' and not can_moderate_from_dashboard(request):
        return json_resp({"success": False, "error": "削除する権限がありません。"}, 403)
    try:
        thread_id = int(body.get('thread_id'))
        ids = list(dict.fromkeys(int(x) for x in body.get('reply_ids')))
    except (TypeError, ValueError):
        return json_resp({"success": False, "error": "対象が不正です。"}, 400)
    if not ids or len(ids) > BULK_REPLY_MAX:
        return json_resp({"success": False, "error": f"一度に選べるのは{BULK_REPLY_MAX}件までです。"}, 400)

    actor = _actor(request)
    done, skipped = [], []
    try:
        ph = ",".join("?" * len(ids))
        rows = await execute_query(
            f"SELECT id, user_id, is_admin, role FROM replies WHERE thread_id = ? AND id IN ({ph})",
            [thread_id] + ids) or []
        is_manager = can_moderate_from_dashboard(request)
        targets = [r['id'] for r in rows
                   if is_manager or not (r.get('role') or r.get('is_admin') or r.get('user_id') == 'STAFF')]
        skipped = [i for i in ids if i not in targets]

        if action == 'hide' and not can_moderate_from_dashboard(request):
            used = await execute_query(
                "SELECT COUNT(*) AS c FROM hidden_replies WHERE hidden_by = ? AND hidden_at >= datetime('now', '-1 day')",
                [actor])
            left = max(0, DEV_BULK_HIDE_DAILY_LIMIT - int(used[0]['c'] if used else 0))
            if targets and not left:
                return json_resp({"success": False, "error": "非表示にできる件数の上限(24時間)に達しました。"}, 429)
            skipped += targets[left:]
            targets = targets[:left]

        for rid in targets:
            if action == 'hide':
                ok = (await _hide_reply(rid, actor, allow_staff=is_manager))[0]
            else:
                ok = await _abone_reply(rid, ADMIN_DELETED_TEXT, thread_id)
            (done if ok else skipped).append(rid)
    except Exception as e:
        print(f"レス一括操作エラー: {e}")
        return json_resp({"success": False, "error": "途中で失敗しました。もう一度検索して確認してください。", "done": done}, 500)
    print(f"[一括{'非表示' if action == 'hide' else '削除'}] by={actor} thread={thread_id} replies={done}")
    return json_resp({"success": True, "done": done, "skipped": skipped})


PROPOSAL_ACTIONS = {'ban': 'BAN', 'delete': '削除', 'shadow': 'サイレントBAN'}


@app.post('/api/admin/proposals')
async def api_admin_proposal_create(request: Request):
    """治安維持部から管理者への推薦。実行はしない(管理者が承認したときに初めて実行される)。
    body: {action: 'ban'|'delete'|'shadow', target_type, target_id, days?, note?, report_id?}"""
    if not can_access_dashboard(request):
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    body = await get_json_silent(request) or {}
    action = (body.get('action') or '').strip()
    target_type = (body.get('target_type') or '').strip()
    target_id = str(body.get('target_id') or '').strip()
    note = (body.get('note') or '').strip()[:300]
    days = None
    if action not in PROPOSAL_ACTIONS or target_type not in _MOD_TYPES or not target_id:
        return json_resp({"success": False, "error": "推薦内容が不正です。"}, 400)
    if action == 'delete' and target_type not in ('reply', 'thread'):
        return json_resp({"success": False, "error": "削除を推薦できるのはレスとスレッドだけです。"}, 400)
    if action == 'shadow':
        try:
            days = int(body.get('days') or 0)
        except (TypeError, ValueError):
            days = 0
        if days not in SHADOW_DAYS_CHOICES:
            return json_resp({"success": False, "error": "期間が不正です。"}, 400)
    try:
        report_id = int(body.get('report_id')) if body.get('report_id') else None
    except (TypeError, ValueError):
        report_id = None
    try:
        dup = await execute_query(
            "SELECT id FROM mod_proposals WHERE status = 'pending' AND action = ? AND target_type = ? "
            "AND target_id = ? LIMIT 1", [action, target_type, target_id])
        if dup:
            return json_resp({"success": True, "already": True})
        await execute_query(
            "INSERT INTO mod_proposals (action, target_type, target_id, days, note, report_id, proposed_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [action, target_type, target_id, days, note, report_id, _actor(request)])
    except Exception as e:
        print(f"推薦登録エラー: {e}")
        return json_resp({"success": False, "error": "推薦の送信に失敗しました。"}, 500)
    return json_resp({"success": True})


@app.post('/api/admin/proposals/{proposal_id}/decide')
async def api_admin_proposal_decide(request: Request, proposal_id: int):
    """推薦への最終判断(管理者のみ)。approve=サーバー側で実行 / reject=却下。
    body: {decision: 'approve'|'reject', note?}"""
    if not can_moderate_from_dashboard(request):
        return json_resp({"success": False, "error": "権限がありません。"}, 403)
    body = await get_json_silent(request) or {}
    decision = (body.get('decision') or '').strip()
    note = (body.get('note') or '').strip()[:300]
    if decision not in ('approve', 'reject'):
        return json_resp({"success": False, "error": "不正な判断です。"}, 400)
    rows = await execute_query("SELECT * FROM mod_proposals WHERE id = ?", [proposal_id])
    if not rows:
        return json_resp({"success": False, "error": "推薦が見つかりません。"}, 404)
    p = rows[0]
    if p.get('status') != 'pending':
        return json_resp({"success": False, "error": "この推薦は既に判断済みです。"}, 409)

    if decision == 'approve':
        # 先に「判断済み」にして取り合う(二重クリック・複数の管理者による二重実行を防ぐ)。失敗したら未判断に戻す。
        # 一時的な合言葉を decided_by に書き込み、読み戻して自分の書き込みが残っていたときだけ実行する。
        token = secrets.token_hex(8)
        await execute_query(
            "UPDATE mod_proposals SET status = 'approved', decided_by = ?, decided_at = datetime('now'), "
            "decision_note = ? WHERE id = ? AND status = 'pending'", [token, note, proposal_id])
        mine = await execute_query("SELECT decided_by FROM mod_proposals WHERE id = ?", [proposal_id])
        if not mine or mine[0].get('decided_by') != token:
            return json_resp({"success": False, "error": "この推薦は既に判断済みです。"}, 409)
        try:
            ok, msg, code = await _run_mod_action(p['action'], p['target_type'], p['target_id'], p.get('days'))
        except Exception as e:
            print(f"推薦の実行エラー(id={proposal_id}): {e}")
            ok, msg, code = False, "実行に失敗しました。", 500
        if not ok:
            await execute_query(
                "UPDATE mod_proposals SET status = 'pending', decided_by = NULL, decided_at = NULL, "
                "decision_note = NULL WHERE id = ?", [proposal_id])
            return json_resp({"success": False, "error": msg}, code)
        await execute_query("UPDATE mod_proposals SET decided_by = ? WHERE id = ?", [_actor(request), proposal_id])
        await _resolve_report(p.get('report_id'), request.session.get('member_id'))
        print(f"[推薦を承認] by={_actor(request)} id={proposal_id} {p['action']} {p['target_type']}={p['target_id']}")
    else:
        await execute_query(
            "UPDATE mod_proposals SET status = 'rejected', decided_by = ?, decided_at = datetime('now'), "
            "decision_note = ? WHERE id = ? AND status = 'pending'", [_actor(request), note, proposal_id])
    return json_resp({"success": True, "decision": decision})


@app.post('/api/admin/reports/{report_id}/status')
async def api_admin_report_status(request: Request, report_id: int):
    # 通報の対応(対応済み/却下/未対応に戻す)は治安維持部も可能
    if not can_access_dashboard(request):
        return json_resp({"success": False, "error": "権限がありません。"}, 403)

    body = await get_json_silent(request) or {}
    new_status = (body.get('status') or '').strip()
    if new_status not in ('open', 'resolved', 'rejected'):
        return json_resp({"success": False, "error": "不正なステータスです。"}, 400)

    try:
        await execute_query(
            "UPDATE reports SET status = ?, handled_by = ?, handled_at = datetime('now') WHERE id = ?",
            [new_status, request.session.get('member_id'), report_id]
        )
    except Exception as e:
        print(f"通報ステータス更新エラー: {e}")
        return json_resp({"success": False, "error": "更新に失敗しました。"}, 500)

    return json_resp({"success": True, "status": new_status})


# =========================
# リバースプロキシ(Cloudflare)配下でのスキーム認識
# =========================
# gunicorn + UvicornWorker構成では、uvicorn.run()に渡すproxy_headers/forwarded_allow_ips
# (下のif __name__=='__main__'ブロック内)は効かない。そのままだとアプリからは全リクエストが
# 「http」に見えてしまい、request.url_for()等が生成する絶対URLがhttp://になる。
# HTTPSページからそのURLへfetch()すると、ブラウザにMixed Contentとしてブロックされる
# (このバグで将棋の部屋作成が壊れていた)。
# ProxyHeadersMiddlewareでX-Forwarded-Proto等を信頼させることで、gunicorn経由でも
# アプリが「https」を正しく認識できるようにする。
# trusted_hosts='127.0.0.1'としているのは、gunicornが127.0.0.1:8000にbindしており、
# 手前のCloudflare/プロキシからの接続はローカルから来るため。
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

# =========================
# ポイント取引所 (market_service)
# =========================
# 公式商品(フォント・壁紙: Talk-ch公式名義、adminのみ管理)と、
# 一般ユーザー出品の商品(壁紙・Webプロキシ等)をポイントで売買する機能。
# スキーマと購入トランザクションは market_service 側に集約し、
# ここでは認証・入力検証・画面描画だけを行う。
# ポイント増減は users.points / point_history(既存の台帳)に記録されるため、
# /points の履歴ページにも自動的に反映される。
import market_service
market_service.init(_get_db_conn, _db_lock)


@app.on_event("startup")
async def _market_startup():
    await market_service.ensure_schema()

@app.on_event("startup")
async def _casino_startup():
    await casino_service.ensure_schema()


MARKET_MAX_IMAGE_BYTES = 8 * 1024 * 1024
MARKET_ALLOWED_IMG_EXT = {'.jpg', '.jpeg', '.png', '.webp'}
# フォント商品用: フォントファイル本体の制限
MARKET_MAX_FONT_BYTES = 15 * 1024 * 1024
MARKET_ALLOWED_FONT_EXT = {'.woff2', '.woff', '.ttf', '.otf'}
MARKET_FONT_MIME = {
    '.woff2': 'font/woff2', '.woff': 'font/woff',
    '.ttf': 'font/ttf', '.otf': 'font/otf',
}
MARKET_TITLE_MAX = 60
MARKET_DESC_MAX = 2000
MARKET_PRICE_MAX = 1000000
MARKET_USER_TYPES = ('wallpaper', 'proxy', 'other')    # 一般ユーザーが新規出品できる種別(フォントは公式のみ)
MARKET_OFFICIAL_TYPES = ('font', 'wallpaper')          # 公式商品の種別
MARKET_IMG_ERR = {
    'required': 'この種別の商品は画像が必須です。',
    'type': '画像形式は jpg / png / webp のみ対応しています。',
    'size': '画像は8MB以下にしてください。',
    'upload': '画像のアップロードに失敗しました。時間をおいて再度お試しください。',
    'font_required': 'フォント商品にはフォントファイルのアップロードが必要です。',
    'font_type': 'フォント形式は woff2 / woff / ttf / otf のみ対応しています。',
    'font_size': 'フォントファイルは15MB以下にしてください。',
    'font_upload': 'フォントファイルのアップロードに失敗しました。時間をおいて再度お試しください。',
}
MARKET_BUY_ERR = {
    'insufficient_balance': 'ポイントが不足しています。',
    'already_purchased': 'この商品は購入済みです。',
    'own_item': '自分が出品した商品は購入できません。',
    'not_found': '商品が見つかりません(削除された可能性があります)。',
    'no_content': 'この商品は購入者に渡す内容が未設定のため、購入できません。',
    'server_error': 'サーバーエラーが発生しました。時間をおいて再度お試しください。',
}


def _is_market_admin(request: Request) -> bool:
    """公式商品を出品・編集・削除できるのは admin ロールのみ(sub_admin は不可)。
    なお admin アカウント自身が出品者になることはない(公式商品の seller は NULL)。"""
    return request.session.get('staff_role') == 'admin'


def _can_moderate_market(request: Request) -> bool:
    """取引所の商品を「誰の出品であっても」削除できる権限。

    公式商品・一般ユーザーの商品のどちらも、通報への対応など運営判断で
    取り下げる必要があるため、板の管理者(admin / sub_admin)に許す。
    admin だけに絞りたい場合はこの戻り値を
    `request.session.get('staff_role') == 'admin'` に変えること。
    """
    return can_manage_board(request)


def _market_process_image(contents: bytes) -> bytes:
    """出品画像を最大1600pxのWebPに変換する(Pillowで実際にデコードし、
    拡張子偽装された非画像ファイルを弾く)。EXIFの向きも補正する。"""
    img = security_guard.open_image_safely(contents, draft_to=(1600, 1600))
    img = ImageOps.exif_transpose(img)
    img.thumbnail((1600, 1600))
    if img.mode != 'RGB':
        img = img.convert('RGB')
    buf = io.BytesIO()
    img.save(buf, format='WEBP', quality=85)
    return buf.getvalue()


async def _market_handle_font_file(form, required=False):
    """フォームの 'font_file' を検証して R2 に保存し、(url, err) を返す。
    購入者本人の画面にだけ読み込まれるフォントファイル用。"""
    upload = form.get('font_file')
    if upload is None or not getattr(upload, 'filename', ''):
        return (None, 'required') if required else (None, None)
    ext = os.path.splitext(secure_filename(upload.filename))[1].lower()
    if ext not in MARKET_ALLOWED_FONT_EXT:
        return None, 'font_type'
    contents = await upload.read()
    if len(contents) > MARKET_MAX_FONT_BYTES:
        return None, 'font_size'
    # 拡張子だけを偽装した任意ファイルを保存・配信しないよう、主要形式のmagic bytesも検査する。
    signatures = {
        '.woff2': (b'wOF2',),
        '.woff': (b'wOFF',),
        '.ttf': (b'\x00\x01\x00\x00', b'true'),
        '.otf': (b'OTTO',),
    }
    if not any(contents.startswith(sig) for sig in signatures[ext]):
        return None, 'font_type'
    key = f"market/fonts/{uuid.uuid4().hex}{ext}"
    try:
        await run_in_threadpool(
            s3_client.put_object,
            Bucket=R2_BUCKET_NAME,
            Key=key,
            Body=contents,
            ContentType=MARKET_FONT_MIME[ext],
            CacheControl='public, max-age=31536000, immutable',
        )
    except Exception as e:
        print(f"取引所フォントアップロードエラー: {e}")
        return None, 'upload'
    return f"{R2_PUBLIC_URL.rstrip('/')}/{key}", None


async def _market_handle_secret_file(form, member_id, exclude_item_id=None, check_daily=True):
    """デジタル商品の購入者限定ファイル('secret_file')を検証してR2に保存する。
    戻り値: (info, err)。info = {'key','name','size'} / ファイル未選択なら (None, None)。
    err は画面に出す日本語の文言。"""
    upload = form.get('secret_file')
    if upload is None or not getattr(upload, 'filename', ''):
        return None, None
    raw_name = upload.filename or ''
    if not market_service.is_allowed_secret_file(raw_name):
        return None, 'ファイル形式は zip / pdf / txt / md / csv / json / 画像 / フォントのみ対応しています。'
    max_bytes = market_service.SECRET_FILE_MAX_BYTES
    contents = await upload.read(max_bytes + 1)
    if len(contents) > max_bytes:
        return None, f'ファイルは{max_bytes // (1024 * 1024)}MB以下にしてください。'
    if not contents:
        return None, 'ファイルが空です。'
    if not market_service.file_matches_extension(raw_name, contents[:32]):
        return None, 'ファイルの中身が拡張子と一致しません。'
    limit_err = await market_service.seller_limit_error(
        member_id, len(contents), exclude_item_id=exclude_item_id, check_daily=check_daily)
    if limit_err:
        return None, limit_err
    ext = os.path.splitext(raw_name)[1].lower()
    key = f"market/private/{uuid.uuid4().hex}{ext}"
    try:
        await run_in_threadpool(
            s3_client.put_object,
            Bucket=R2_BUCKET_NAME,
            Key=key,
            Body=contents,
            ContentType='application/octet-stream',
            CacheControl='private, no-store',
        )
    except Exception as e:
        print(f"取引所限定ファイルのアップロードエラー: {e}")
        return None, 'ファイルのアップロードに失敗しました。時間をおいて再度お試しください。'
    return {'key': key, 'name': market_service.clean_file_name(raw_name), 'size': len(contents)}, None


async def _market_delete_r2_key(key):
    """R2のオブジェクトを消す(失敗しても処理は止めない)。"""
    if not key:
        return
    try:
        await run_in_threadpool(s3_client.delete_object, Bucket=R2_BUCKET_NAME, Key=key)
    except Exception as e:
        print(f"取引所ファイル削除エラー: {e}")


async def _market_handle_image(form, required=False):
    """フォームの 'image' を検証して R2 に保存し、(url, err) を返す。"""
    upload = form.get('image')
    if upload is None or not getattr(upload, 'filename', ''):
        return (None, 'required') if required else (None, None)
    ext = os.path.splitext(secure_filename(upload.filename))[1].lower()
    if ext not in MARKET_ALLOWED_IMG_EXT:
        return None, 'type'
    contents = await upload.read()
    if len(contents) > MARKET_MAX_IMAGE_BYTES:
        return None, 'size'
    try:
        webp = await security_guard.run_image_job(_market_process_image, contents)
    except Image.DecompressionBombError:
        return None, 'size'
    except Exception:
        return None, 'type'
    key = f"market/{uuid.uuid4().hex}.webp"
    try:
        await run_in_threadpool(
            s3_client.put_object,
            Bucket=R2_BUCKET_NAME,
            Key=key,
            Body=webp,
            ContentType='image/webp',
            CacheControl='public, max-age=31536000, immutable',
        )
    except Exception as e:
        print(f"取引所画像アップロードエラー: {e}")
        return None, 'upload'
    return f"{R2_PUBLIC_URL.rstrip('/')}/{key}", None


def _market_redirect(url, ok=None, err=None):
    if ok:
        url += ('&' if '?' in url else '?') + 'ok=' + quote(ok)
    if err:
        url += ('&' if '?' in url else '?') + 'err=' + quote(err)
    return RedirectResponse(url=url, status_code=303)


def _market_validate_form(form, allowed_types):
    """出品/編集フォームの共通検証。(values, err_message)"""
    item_type = form.get('item_type')
    if item_type not in allowed_types:
        return None, '種別が不正です。'
    title = (form.get('title') or '').strip()
    if not (1 <= len(title) <= MARKET_TITLE_MAX):
        return None, f'タイトルは1〜{MARKET_TITLE_MAX}文字で入力してください。'
    description = (form.get('description') or '').strip()[:MARKET_DESC_MAX]
    try:
        price = int(form.get('price', ''))
    except (TypeError, ValueError):
        price = 0
    if not (1 <= price <= MARKET_PRICE_MAX):
        return None, f'価格は1〜{MARKET_PRICE_MAX}ポイントで設定してください。'
    secret_url = None
    if item_type == 'proxy':
        secret_url = (form.get('secret_url') or '').strip()
        if not secret_url.startswith(('http://', 'https://')) or len(secret_url) > 500:
            return None, '限定URLが不正です。http(s):// で始まる500文字以内のURLを入力してください。'
    secret_text = ''
    if item_type == 'other':
        secret_text = market_service.clean_secret_text(form.get('secret_text'))
    values = {
        'item_type': item_type, 'title': title, 'description': description,
        'price': price, 'secret_url': secret_url,
    }
    if item_type == 'other':
        values['secret_text'] = secret_text
    return values, None


# =========================
# 取引所で購入した「壁紙」「フォント」のスレッド画面への反映
# =========================
# 壁紙: 購入して「適用」した人から見たスレッドの背景が変わる(見る人ごとに違う)。
# フォント: 購入して「適用」した人のレスが、そのフォントで表示される
#           (誰から見ても、その人のレスだけフォントが変わる)。
# フォントは「投稿者ごと」に異なるため、レス一覧を返すすべての経路で
# 「投稿者が適用中のフォント」をまとめて解決し、各レスに付与する。

_FONT_FORMATS = {
    '.woff2': 'woff2',
    '.woff': 'woff',
    '.ttf': 'truetype',
    '.otf': 'opentype',
}


def _font_format_from_url(url: str) -> str:
    """フォントファイルのURLから @font-face の format() 用の文字列を求める。
    未知の拡張子は最も一般的な woff2 として扱う(ブラウザ側で判別できるため実害はない)。"""
    ext = os.path.splitext(urlparse(url or '').path)[1].lower()
    return _FONT_FORMATS.get(ext, 'woff2')


def _collect_thread_fonts(replies) -> list:
    """レス一覧で実際に使われているフォントを重複なく集め、
    テンプレート側の @font-face 定義用のリストにする。

    戻り値: [{'item_id': int, 'url': str, 'format': str}, ...]
    """
    fonts = {}
    for r in replies or []:
        item_id = r.get('font_item_id')
        url = r.get('font_url')
        if item_id and url and item_id not in fonts:
            fonts[item_id] = url
    return [
        {'item_id': item_id, 'url': url, 'format': _font_format_from_url(url)}
        for item_id, url in fonts.items()
    ]


async def _attach_reply_fonts(replies):
    """レス一覧の各レスに、投稿者が適用中のフォント情報を付与する。

    未ログインの閲覧者にも同じ見た目にしたいので、ビューアの状態に関係なく
    常に解決する。対象の投稿者全員分を market_service 側で1本のSELECTに
    まとめて引く(レス1件ごとに問い合わせるN+1を避ける)。
    """
    if not replies:
        return replies
    try:
        fonts = await market_service.get_equipped_fonts_by_public_ids(
            {r.get('poster_public_id') for r in replies if r.get('poster_public_id')}
        )
    except Exception as e:
        print(f"適用フォント取得エラー: {e}")
        fonts = {}
    for r in replies:
        font = fonts.get(r.get('poster_public_id'))
        r['font_item_id'] = font['item_id'] if font else None
        r['font_url'] = font['font_url'] if font else None
        r['font_title'] = font['title'] if font else None
    return replies


@app.get('/market')
async def market_page(request: Request):
    """ポイント取引所のトップ(商品一覧)。"""
    item_type = request.query_params.get('type') or None
    if item_type not in market_service.ITEM_TYPES:
        item_type = None
    current_member = await get_current_member(request)
    balance = None
    if current_member:
        balance = await points_service.get_balance(current_member['id'])
    # スレ一覧と同じ ?page=N 方式のページ分割。
    # 暫定: list_items() の返す一覧をここで切り出している。SQL側(LIMIT/OFFSET)での
    # 分割は market_service.py を確認してから行う。
    try:
        page = max(1, int(request.query_params.get('page', 1)))
    except (TypeError, ValueError):
        page = 1
    per_page = 20
    start = (page - 1) * per_page
    all_items = await market_service.list_items(item_type=item_type) or []
    items = all_items[start:start + per_page]
    has_next = len(all_items) > start + per_page
    for it in items:
        it['created_at'] = _to_jst_string(it.get('created_at'))
    return templates.TemplateResponse(request, 'market.html', {
        'items': items,
        'current_page': page,
        'has_next': has_next,
        'current_type': item_type,
        'current_member': current_member,
        'balance': balance,
        'is_market_admin': _is_market_admin(request),
        'can_moderate_market': _can_moderate_market(request),
        'type_labels': market_service.ITEM_TYPE_LABELS,
        'report_reasons': REPORT_REASONS,
        'ok': request.query_params.get('ok'),
        'err': request.query_params.get('err'),
    })


@app.get('/market/sell')
async def market_sell_form(request: Request):
    if not is_member_logged_in(request):
        return RedirectResponse(url='/login', status_code=303)
    return templates.TemplateResponse(request, 'market_form.html', {
        'mode': 'sell', 'action': '/market/sell', 'item': None,
        'allowed_types': MARKET_USER_TYPES, 'type_labels': market_service.ITEM_TYPE_LABELS,
        'page_title': '商品を出品する',
        'err': request.query_params.get('err'),
    })


@app.post('/market/sell')
async def market_sell_submit(request: Request):
    if not is_member_logged_in(request):
        return RedirectResponse(url='/login', status_code=303)
    member_id = request.session.get('member_id')
    public_id = await get_member_public_id(request)
    if public_id and await is_banned_member_public_id(public_id):
        return text_resp("利用できません。", 403)

    form = await request.form()
    values, err = _market_validate_form(form, MARKET_USER_TYPES)
    if err:
        return _market_redirect('/market/sell', err=err)
    image_url, img_err = await _market_handle_image(form, required=(values['item_type'] == 'wallpaper'))
    if img_err:
        return _market_redirect('/market/sell', err=MARKET_IMG_ERR[img_err])

    asset_url = None
    if values['item_type'] == 'font':
        asset_url, font_err = await _market_handle_font_file(form, required=True)
        if font_err:
            return _market_redirect('/market/sell', err=MARKET_IMG_ERR[font_err])

    # 1日の出品数の上限(種別を問わず)
    limit_err = await market_service.seller_limit_error(member_id, 0)
    if limit_err:
        return _market_redirect('/market/sell', err=limit_err)

    # デジタル商品: 渡す内容(テキストまたはファイル)が必須。ファイルはここでR2へ保存する。
    file_kwargs = {}
    if values['item_type'] == 'other':
        up = form.get('secret_file')
        has_file = bool(up is not None and getattr(up, 'filename', ''))
        content_err = market_service.content_error('other', values.get('secret_text'), None, has_new_file=has_file)
        if content_err:
            return _market_redirect('/market/sell', err=content_err)
        finfo, ferr = await _market_handle_secret_file(form, member_id)
        if ferr:
            return _market_redirect('/market/sell', err=ferr)
        if finfo:
            file_kwargs = {'secret_file_key': finfo['key'], 'secret_file_name': finfo['name'],
                           'secret_file_size': finfo['size']}

    # 18歳以上のコンテンツか(出品者の自己申告)。運営が後から設定することもできる。
    item_id = await market_service.create_item(
        seller_user_id=member_id, is_official=False,
        image_url=image_url, asset_url=asset_url,
        is_adult=bool(form.get('is_adult')), **file_kwargs, **values
    )
    return _market_redirect(f'/market/item/{item_id}', ok='出品しました。')


@app.get('/market/official/new')
async def market_official_form(request: Request):
    """公式商品の出品フォーム。admin のみ。"""
    if not _is_market_admin(request):
        return error_page("権限がありません。", 403)
    return templates.TemplateResponse(request, 'market_form.html', {
        'mode': 'official', 'action': '/market/official/new', 'item': None,
        'allowed_types': MARKET_OFFICIAL_TYPES, 'type_labels': market_service.ITEM_TYPE_LABELS,
        'page_title': '公式商品を出品する(Talk-ch公式)',
        'err': request.query_params.get('err'),
    })


@app.post('/market/official/new')
async def market_official_submit(request: Request):
    if not _is_market_admin(request):
        return text_resp("権限がありません。", 403)
    form = await request.form()
    values, err = _market_validate_form(form, MARKET_OFFICIAL_TYPES)
    if err:
        return _market_redirect('/market/official/new', err=err)
    # 公式商品(フォント/壁紙)は画像必須
    image_url, img_err = await _market_handle_image(form, required=True)
    if img_err:
        return _market_redirect('/market/official/new', err=MARKET_IMG_ERR[img_err])
    # フォント商品はフォントファイル(woff2等)も必須。これが購入後に適用される本体。
    asset_url = None
    if values['item_type'] == 'font':
        asset_url, font_err = await _market_handle_font_file(form, required=True)
        if font_err:
            return _market_redirect('/market/official/new', err=MARKET_IMG_ERR.get(font_err, 'フォントファイルが不正です。'))
    # seller_user_id=None: adminアカウント自身を出品者にはしない
    item_id = await market_service.create_item(
        seller_user_id=None, is_official=True, image_url=image_url, asset_url=asset_url,
        is_adult=bool(form.get('is_adult')), adult_by_admin=True, **values
    )
    return _market_redirect(f'/market/item/{item_id}', ok='公式商品を出品しました。')


@app.get('/market/item/{item_id}')
async def market_item_page(request: Request, item_id: int):
    """商品詳細。WebプロキシのURLは購入者・出品者・管理者にだけ表示される。"""
    current_member = await get_current_member(request)
    viewer_id = current_member['id'] if current_member else None
    is_admin = _is_market_admin(request)
    item = await market_service.get_item_for_view(item_id, viewer_id, is_admin)
    if not item or item['status'] != 'active':
        return error_page("商品が見つかりません。", 404)
    item['created_at'] = _to_jst_string(item.get('created_at'))

    is_own = bool(viewer_id) and item.get('seller_user_id') == viewer_id
    can_manage = (is_own and not item['is_official']) or (bool(item['is_official']) and is_admin)
    # 削除は編集権限より広い: 管理者は公式商品を含め、誰の出品でも取り下げられる。
    can_delete = (is_own and not item['is_official']) or _can_moderate_market(request)
    # 通報は一般ユーザーができる。自分の出品と公式商品は対象外。
    can_report = bool(viewer_id) and not is_own and not item['is_official']
    can_review = (
        bool(viewer_id) and item['viewer_has_purchased']
        and not item['is_official'] and not is_own
    )

    reviews, summary = [], {'avg': None, 'count': 0}
    if not item['is_official']:
        reviews, summary = await asyncio.gather(
            market_service.get_reviews(item_id),
            market_service.get_item_rating_summary(item_id),
        )
        for r in reviews:
            r['created_at'] = _to_jst_string(r.get('created_at'))

    balance = None
    equipped = {'wallpaper': None, 'font': None}
    if current_member:
        balance = await points_service.get_balance(current_member['id'])
        # 適用中の壁紙/フォントを取得し、この商品が適用済みかを画面で示せるようにする
        equipped = await market_service.get_equipped(current_member['id'])

    is_equipped = (
        bool(equipped.get(item['item_type']))
        and equipped[item['item_type']]['item_id'] == item_id
    )

    return templates.TemplateResponse(request, 'market_item.html', {
        'item': item,
        'current_member': current_member,
        'balance': balance,
        'is_equipped': is_equipped,
        'can_apply': item['item_type'] in ('wallpaper', 'font'),
        'is_own': is_own,
        'can_manage': can_manage,
        'can_delete': can_delete,
        'can_report': can_report,
        'can_set_adult': _can_moderate_market(request),
        'can_review': can_review,
        'reviews': reviews,
        'summary': summary,
        'type_labels': market_service.ITEM_TYPE_LABELS,
        'report_reasons': REPORT_REASONS,
        'ok': request.query_params.get('ok'),
        'err': request.query_params.get('err'),
    })


@app.post('/market/item/{item_id}/buy')
async def market_buy(request: Request, item_id: int):
    """購入処理。二重購入・二重消費の防止は market_service.purchase_item の
    トランザクション + UNIQUE制約 + 冪等キーで保証される。"""
    if not is_member_logged_in(request):
        return RedirectResponse(url='/login', status_code=303)
    member_id = request.session.get('member_id')
    public_id = await get_member_public_id(request)
    if public_id and await is_banned_member_public_id(public_id):
        return text_resp("利用できません。", 403)
    result = await market_service.purchase_item(item_id, member_id)
    if result['success']:
        return _market_redirect(
            f'/market/item/{item_id}',
            ok=f"購入しました({result['price']}pt)。インベントリに追加されました。",
        )
    err_msg = MARKET_BUY_ERR.get(result['error'], '購入に失敗しました。')
    # 原因の詳細は管理者にだけ画面表示する(一般ユーザーにDBエラー内容は見せない)。
    if result.get('detail') and _is_market_admin(request):
        err_msg += f" [詳細: {result['detail'][:300]}]"
    return _market_redirect(
        f'/market/item/{item_id}',
        err=err_msg,
    )


@app.get('/market/item/{item_id}/edit')
async def market_edit_form(request: Request, item_id: int):
    if not is_member_logged_in(request):
        return RedirectResponse(url='/login', status_code=303)
    member_id = request.session.get('member_id')
    is_admin = _is_market_admin(request)
    item = await market_service.get_item(item_id)
    if not item or item['status'] != 'active':
        return error_page("商品が見つかりません。", 404)
    is_own = item.get('seller_user_id') == member_id
    # 公式商品は admin のみ、一般商品は出品者本人のみ編集可能
    if not ((is_own and not item['is_official']) or (item['is_official'] and is_admin)):
        return error_page("権限がありません。", 403)
    # 編集画面には現在のURLを表示するため権限確認後に secret 込みで取得
    full = await market_service.get_item_full(item_id)
    return templates.TemplateResponse(request, 'market_form.html', {
        'mode': 'edit', 'action': f'/market/item/{item_id}/edit', 'item': full,
        'allowed_types': MARKET_OFFICIAL_TYPES if item['is_official'] else tuple(dict.fromkeys((*MARKET_USER_TYPES, item['item_type']))),
        'type_labels': market_service.ITEM_TYPE_LABELS,
        'page_title': '商品を編集する',
        'err': request.query_params.get('err'),
    })


@app.post('/market/item/{item_id}/edit')
async def market_edit_submit(request: Request, item_id: int):
    if not is_member_logged_in(request):
        return RedirectResponse(url='/login', status_code=303)
    member_id = request.session.get('member_id')
    is_admin = _is_market_admin(request)
    item = await market_service.get_item(item_id)
    if not item or item['status'] != 'active':
        return text_resp("商品が見つかりません。", 404)
    is_own = item.get('seller_user_id') == member_id
    if not ((is_own and not item['is_official']) or (item['is_official'] and is_admin)):
        return text_resp("権限がありません。", 403)

    form = await request.form()
    # 一般ユーザーの既存フォント商品(フォント出品禁止になる前に出品されたもの)も、
    # 編集・削除はできるよう、その商品自身の種別は許可する(種別の変更は下で禁止している)。
    allowed = MARKET_OFFICIAL_TYPES if item['is_official'] else tuple(dict.fromkeys((*MARKET_USER_TYPES, item['item_type'])))
    values, err = _market_validate_form(form, allowed)
    if err:
        return _market_redirect(f'/market/item/{item_id}/edit', err=err)
    # 種別は変更不可とする(購入者の保護のため)。元の種別を維持する。
    values['item_type'] = item['item_type']
    image_url, img_err = await _market_handle_image(form, required=False)
    if img_err:
        return _market_redirect(f'/market/item/{item_id}/edit', err=MARKET_IMG_ERR[img_err])

    if item['item_type'] == 'proxy':
        # プロキシ商品はURLも更新可能(空欄なら既存のまま)
        new_url = (form.get('secret_url') or '').strip()
        if new_url:
            if not new_url.startswith(('http://', 'https://')) or len(new_url) > 500:
                return _market_redirect(f'/market/item/{item_id}/edit', err='URLが不正です。')
            values['secret_url'] = new_url
        else:
            values['secret_url'] = None
    else:
        values['secret_url'] = None

    # デジタル商品: 限定テキスト・ファイルの更新(空欄・未選択なら既存のまま)
    other_kwargs = {}
    old_file_key = None
    if item['item_type'] == 'other':
        full_now = await market_service.get_item_full(item_id)
        up = form.get('secret_file')
        has_new_file = bool(up is not None and getattr(up, 'filename', ''))
        new_text = values.get('secret_text') or ''
        clear_text = bool(form.get('clear_secret_text')) and not new_text
        clear_file = bool(form.get('clear_secret_file')) and not has_new_file
        # 削除チェック後の状態でも、渡す内容が残るかを確認する
        remain = dict(full_now or {})
        if clear_text:
            remain['secret_text'] = ''
        if clear_file:
            remain['secret_file_key'] = ''
        content_err = market_service.content_error('other', new_text, None, has_new_file=has_new_file, existing=remain)
        if content_err:
            return _market_redirect(f'/market/item/{item_id}/edit', err=content_err)
        finfo, ferr = await _market_handle_secret_file(form, member_id, exclude_item_id=item_id, check_daily=False)
        if ferr:
            return _market_redirect(f'/market/item/{item_id}/edit', err=ferr)
        other_kwargs = {'secret_text': new_text, 'clear_secret_text': clear_text, 'clear_secret_file': clear_file}
        if finfo:
            other_kwargs.update(secret_file_key=finfo['key'], secret_file_name=finfo['name'],
                                secret_file_size=finfo['size'])
        if finfo or clear_file:
            old_file_key = (full_now or {}).get('secret_file_key')

    # フォント商品はフォントファイルも差し替え可能(未選択なら既存のまま)
    asset_url = None
    if item['item_type'] == 'font':
        asset_url, font_err = await _market_handle_font_file(form, required=False)
        if font_err:
            return _market_redirect(f'/market/item/{item_id}/edit', err=MARKET_IMG_ERR.get(font_err, 'フォントファイルが不正です。'))

    # 18歳以上フラグ: フォームに目印(adult_field)がある場合だけ更新する。
    # 運営が設定したもの(adult_by_admin)は、出品者本人は解除できない。
    adult_arg = None
    if form.get('adult_field'):
        if item.get('adult_by_admin') and not _can_moderate_market(request):
            adult_arg = None
        else:
            adult_arg = bool(form.get('is_adult'))

    await market_service.update_item(
        item_id,
        title=values['title'], description=values['description'], price=values['price'],
        image_url=image_url, secret_url=values['secret_url'], asset_url=asset_url,
        is_adult=adult_arg, **other_kwargs,
    )
    # 差し替え・削除で不要になった古いファイルをR2から消す
    if old_file_key:
        await _market_delete_r2_key(old_file_key)
    return _market_redirect(f'/market/item/{item_id}', ok='商品を更新しました。')


@app.post('/market/item/{item_id}/adult')
async def market_set_adult(request: Request, item_id: int):
    """運営(管理者)が、商品を18歳以上のコンテンツとして設定/解除する。
    運営が設定したものは、出品者は解除できない。"""
    if not _can_moderate_market(request):
        return text_resp("権限がありません。", 403)
    item = await market_service.get_item(item_id)
    if not item or item['status'] != 'active':
        return text_resp("商品が見つかりません。", 404)
    form = await request.form()
    make_adult = (form.get('value') == '1')
    await market_service.set_adult(item_id, make_adult, by_admin=True)
    return _market_redirect(
        f'/market/item/{item_id}',
        ok='18歳以上のコンテンツとして設定しました。' if make_adult else '18歳以上の設定を解除しました。',
    )


_ADULT_PLACEHOLDER_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 300" width="400" height="300">'
    '<rect width="400" height="300" fill="#1f2937"/>'
    '<circle cx="200" cy="130" r="62" fill="none" stroke="#f87171" stroke-width="10"/>'
    '<text x="200" y="148" font-family="sans-serif" font-size="46" font-weight="700" fill="#f87171" text-anchor="middle">18+</text>'
    '<text x="200" y="244" font-family="sans-serif" font-size="20" fill="#9ca3af" text-anchor="middle">商品ページで確認してから表示</text>'
    '</svg>'
)


@app.get('/market/adult-placeholder.svg')
async def market_adult_placeholder():
    """18歳以上の商品の、一覧用の伏せ画像。"""
    return Response(
        content=_ADULT_PLACEHOLDER_SVG, media_type='image/svg+xml',
        headers={'Cache-Control': 'public, max-age=86400'},
    )


@app.post('/market/item/{item_id}/delete')
async def market_delete(request: Request, item_id: int):
    """商品の削除(論理削除)。

    削除できるのは次のいずれか:
      - 一般商品の出品者本人
      - 板の管理者(admin / sub_admin) … 公式商品・他人の商品を問わず削除できる
        (通報への対応などを運営判断で行えるようにするため)
    削除は status='removed' の論理削除で、購入済みユーザーのインベントリ・
    ポイント履歴からは消えない。適用中の壁紙/フォントも購入記録が残る限り
    そのまま使い続けられる。
    """
    if not is_member_logged_in(request):
        return RedirectResponse(url='/login', status_code=303)
    member_id = request.session.get('member_id')
    item = await market_service.get_item(item_id)
    if not item or item['status'] != 'active':
        return text_resp("商品が見つかりません。", 404)
    is_own = item.get('seller_user_id') == member_id
    is_moderator = _can_moderate_market(request)
    if not ((is_own and not item['is_official']) or is_moderator):
        return text_resp("権限がありません。", 403)
    await market_service.set_status(item_id, 'removed')
    if is_moderator and not is_own:
        # 通報対応などで運営が取り下げた商品は、限定ファイルの配布も止める(R2からも削除)
        await _market_delete_r2_key(await market_service.purge_secret_file(item_id))
        return _market_redirect('/market', ok=f'「{item["title"]}」を管理者として削除しました。')
    return _market_redirect('/market', ok='商品を削除しました。')


@app.get('/market/item/{item_id}/download')
async def market_download(request: Request, item_id: int):
    """デジタル商品の限定ファイルのダウンロード。購入者・出品者・管理者だけが取得できる。
    ブラウザで開かれて実行されないよう、常に保存扱い・型の自動判別なしで返す。"""
    if not is_member_logged_in(request):
        return RedirectResponse(url='/login', status_code=303)
    member_id = request.session.get('member_id')
    public_id = await get_member_public_id(request)
    if public_id and await is_banned_member_public_id(public_id):
        return text_resp("利用できません。", 403)
    target = await market_service.get_download_target(item_id, member_id, _is_market_admin(request))
    if not target:
        return text_resp("ファイルが見つかりません。", 404)
    try:
        obj = await run_in_threadpool(s3_client.get_object, Bucket=R2_BUCKET_NAME, Key=target['key'])
    except Exception as e:
        print(f"取引所ファイル取得エラー (item={item_id}): {e}")
        return text_resp("ファイルが見つかりません。", 404)
    body = obj['Body']
    headers = {
        'Content-Disposition': "attachment; filename*=UTF-8''" + quote(target['name']),
        'X-Content-Type-Options': 'nosniff',
        'Cache-Control': 'private, no-store',
    }
    if obj.get('ContentLength') is not None:
        headers['Content-Length'] = str(obj['ContentLength'])
    return StreamingResponse(body.iter_chunks(64 * 1024), media_type='application/octet-stream', headers=headers)


@app.post('/market/item/{item_id}/review')
async def market_review(request: Request, item_id: int):
    """購入者による評価(★1〜5 + コメント)。公式商品・未購入・自分の出品は不可。"""
    if not is_member_logged_in(request):
        return RedirectResponse(url='/login', status_code=303)
    member_id = request.session.get('member_id')
    item = await market_service.get_item(item_id)
    if not item:
        return text_resp("商品が見つかりません。", 404)
    if item['is_official']:
        return _market_redirect(f'/market/item/{item_id}', err='公式商品は評価できません。')
    if item.get('seller_user_id') == member_id:
        return _market_redirect(f'/market/item/{item_id}', err='自分の出品は評価できません。')
    if not await market_service.has_purchased(item_id, member_id):
        return _market_redirect(f'/market/item/{item_id}', err='購入した商品のみ評価できます。')

    form = await request.form()
    try:
        rating = int(form.get('rating', ''))
    except (TypeError, ValueError):
        rating = 0
    if not (1 <= rating <= 5):
        return _market_redirect(f'/market/item/{item_id}', err='評価は★1〜5で選択してください。')
    comment = (form.get('comment') or '').strip()[:500]
    try:
        await market_service.upsert_review(item_id, member_id, rating, comment)
    except Exception as e:
        print(f"market review error (item={item_id}, user={member_id}): {type(e).__name__}: {e}")
        msg = '評価の投稿に失敗しました。'
        # ログを見られない環境向けに、管理者にだけ原因を画面表示する。
        if _is_market_admin(request):
            msg += f" [詳細: {type(e).__name__}: {str(e)[:300]}]"
        return _market_redirect(f'/market/item/{item_id}', err=msg)
    return _market_redirect(f'/market/item/{item_id}', ok='評価を投稿しました。')


@app.get('/market/inventory')
async def market_inventory(request: Request):
    """購入済み商品の一覧(インベントリ)。プロキシのURLもここから参照できる。
    壁紙/フォントはここから「適用」「解除」ができる。"""
    if not is_member_logged_in(request):
        return RedirectResponse(url='/login', status_code=303)
    member_id = request.session.get('member_id')
    purchases, equipped = await asyncio.gather(
        market_service.get_inventory(member_id),
        market_service.get_equipped(member_id),
    )
    for p in purchases:
        p['purchased_at'] = _to_jst_string(p.get('purchased_at'))
    return templates.TemplateResponse(request, 'market_inventory.html', {
        'purchases': purchases,
        'equipped': equipped,
        'type_labels': market_service.ITEM_TYPE_LABELS,
        'current_member': await get_current_member(request),
        'ok': request.query_params.get('ok'),
        'err': request.query_params.get('err'),
    })


@app.post('/market/item/{item_id}/apply')
async def market_apply(request: Request, item_id: int):
    """購入済みの壁紙/フォントを自分の画面表示に適用する。"""
    if not is_member_logged_in(request):
        return RedirectResponse(url='/login', status_code=303)
    member_id = request.session.get('member_id')
    result = await market_service.apply_item(item_id, member_id)
    if result['success']:
        return _market_redirect('/market/inventory', ok='適用しました。ページを開き直すと反映されます。')
    err_map = {
        'not_purchased': '購入済みの商品のみ適用できます。',
        'not_applicable': 'この種別の商品は適用できません(壁紙/フォントのみ)。',
    }
    return _market_redirect(
        '/market/inventory',
        err=err_map.get(result['error'], '適用に失敗しました。時間をおいて再度お試しください。'),
    )


@app.post('/market/unequip/{item_type}')
async def market_unequip(request: Request, item_type: str):
    """適用中の壁紙/フォントを解除する。"""
    if not is_member_logged_in(request):
        return RedirectResponse(url='/login', status_code=303)
    if item_type not in ('wallpaper', 'font'):
        return text_resp("不正な種別です。", 400)
    await market_service.unequip_item(item_type, request.session.get('member_id'))
    label = '壁紙' if item_type == 'wallpaper' else 'フォント'
    return _market_redirect('/market/inventory', ok=f'{label}の適用を解除しました。')


@app.get('/market/shop/{public_id}')
async def market_shop(request: Request, public_id: str):
    """ユーザーごとのショップページ。出品中の商品・受けた評価を表示する。"""
    res = await execute_query(
        "SELECT id, username, public_id, icon_path, bio FROM users WHERE public_id = ?",
        [public_id],
    )
    if not res:
        return error_page("そのユーザーは見つかりませんでした。", 404)
    seller = res[0]
    items, summary, reviews = await asyncio.gather(
        market_service.shop_items(seller['id']),
        market_service.seller_rating_summary(seller['id']),
        market_service.reviews_for_seller(seller['id'], limit=20),
    )
    for it in items:
        it['created_at'] = _to_jst_string(it.get('created_at'))
    for r in reviews:
        r['created_at'] = _to_jst_string(r.get('created_at'))
    return templates.TemplateResponse(request, 'market_shop.html', {
        'seller': seller,
        'items': items,
        'summary': summary,
        'reviews': reviews,
        'type_labels': market_service.ITEM_TYPE_LABELS,
        'current_member': await get_current_member(request),
    })



# =========================
# カジノ
# =========================

@app.get('/casino')
async def casino_hub(request: Request):
    """カジノのハブ。ゲーム一覧と今日の成績を表示する。"""
    current_member = await get_current_member(request)
    stats = None
    balance = None
    if current_member:
        stats, balance = await asyncio.gather(
            casino_service.stats_today(current_member['id']),
            points_service.get_balance(current_member['id']),
        )

    games = [
        {
            'key': g.key, 'label': g.label, 'icon': g.icon,
            'description': g.description,
            'min_bet': g.min_bet, 'max_bet': g.max_bet,
        }
        for g in casino_service.all_games()
    ]

    return templates.TemplateResponse(request, 'casino.html', {
        'current_member': current_member,
        'games': games,
        'stats': stats,
        'balance': balance,
        'daily_loss_limit': casino_service.DAILY_LOSS_LIMIT,
        'unread_dm_count': await get_unread_dm_count(request),
    })


@app.get('/casino/{game_key}')
async def casino_game_page(request: Request, game_key: str):
    """個別ゲームのページ。テンプレートは各ゲームの Game.template を使う。"""
    if not is_member_logged_in(request):
        return RedirectResponse(url='/login', status_code=303)
    game = casino_service.get_game(game_key)
    if not game:
        return error_page("そのゲームは見つかりません。", 404)

    member_id = request.session.get('member_id')
    balance, history, stats, current_member = await asyncio.gather(
        points_service.get_balance(member_id),
        casino_service.recent_bets(member_id, game=game_key, limit=20),
        casino_service.stats_today(member_id),
        get_current_member(request),
    )
    for h in history:
        h['created_at'] = _to_jst_string(h.get('created_at'))
        try:
            h['detail'] = json.loads(h.get('detail') or '{}')
        except Exception:
            h['detail'] = {}

    # 2段階ゲーム(ビデオポーカー等)は、配ったまま閉じた進行中の手があれば続きから遊べるようにする
    pending = await casino_service.get_open_session(member_id, game_key) if game.interactive else None

    return templates.TemplateResponse(request, game.template, {
        'pending': pending,
        'game': {
            'key': game.key, 'label': game.label, 'icon': game.icon,
            'description': game.description,
            'min_bet': game.min_bet, 'max_bet': game.max_bet,
            'rules': game.rules,
        },
        'current_member': current_member,
        'balance': balance,
        'history': history,
        'stats': stats,
        'daily_loss_limit': casino_service.DAILY_LOSS_LIMIT,
        'unread_dm_count': await get_unread_dm_count(request),
    })


_CASINO_ERR_MAP = {
    'unknown_game': "そのゲームは見つかりません。",
    'invalid_bet': "賭け金が範囲外です。",
    'insufficient_balance': "ポイントが足りません。",
    'daily_limit': f"本日の損失上限({casino_service.DAILY_LOSS_LIMIT}pt)に達しました。日付が変わるとまた遊べます。",
    'cooldown': "操作が速すぎます。少し待ってください。",
    'duplicate_request': "同じ操作がすでに処理されています。",
    'pending_session': "前回の続きがあります。そのまま続けてください。",
    'no_session': "この勝負は見つからないか、すでに終了しています。ページを開き直してください。",
    'invalid_action': "選択が正しくありません。",
}


async def _casino_member_or_error(request: Request):
    """カジノAPI共通の認証・BANチェック。(member_id, エラー応答) を返す。"""
    member_id, err = await _require_member(request)
    if err:
        return None, err
    public_id = await get_member_public_id(request)
    if public_id and await is_banned_member_public_id(public_id):
        return None, json_resp({"success": False, "error": "利用できません。"}, 403)
    return member_id, None


@app.post('/api/casino/{game_key}/start')
async def api_casino_start(request: Request, game_key: str):
    """2段階ゲーム(ビデオポーカー)の「賭けて配る」。進行中の手があるときは続きの情報を返す。"""
    member_id, err = await _casino_member_or_error(request)
    if err:
        return err
    game = casino_service.get_game(game_key)
    if not game or not game.interactive:
        return json_resp({"success": False, "error": "そのゲームは見つかりません。"}, 404)

    body = await get_json_silent(request) or {}
    try:
        bet = int(body.get('bet'))
    except (TypeError, ValueError):
        return json_resp({"success": False, "error": "賭け金は整数で指定してください。"}, 400)
    request_id = str(body.get('request_id') or '').strip()[:64] or None

    try:
        result = await casino_service.start_interactive(member_id, game_key, bet, request_id)
    except Exception as e:
        print(f"カジノ開始エラー({game_key}): {e}")
        return json_resp({"success": False, "error": "サーバーエラーが発生しました。"}, 500)

    if result['success']:
        return json_resp({"success": True, "session_id": result['session_id'], "bet": result['bet'],
                          "view": result['view'], "balance": result['balance']})
    payload = {"success": False, "error": _CASINO_ERR_MAP.get(result['error'], "実行に失敗しました。"),
               "code": result['error'], "balance": result.get('balance', 0)}
    if result['error'] == 'pending_session' and result.get('view') is not None:
        payload.update({"session_id": result.get('session_id'), "bet": result.get('bet'), "view": result['view']})
    return json_resp(payload, 400)


@app.post('/api/casino/{game_key}/resolve')
async def api_casino_resolve(request: Request, game_key: str):
    """2段階ゲームの「選んで勝負」。残すカードなどの選択を受けて結果を確定する。"""
    member_id, err = await _casino_member_or_error(request)
    if err:
        return err
    game = casino_service.get_game(game_key)
    if not game or not game.interactive:
        return json_resp({"success": False, "error": "そのゲームは見つかりません。"}, 404)

    body = await get_json_silent(request) or {}
    try:
        session_id = int(body.get('session_id'))
    except (TypeError, ValueError):
        return json_resp({"success": False, "error": "勝負の指定が正しくありません。"}, 400)
    action = body.get('action') if isinstance(body.get('action'), dict) else {}

    try:
        result = await casino_service.resolve_interactive(member_id, game_key, session_id, action)
    except Exception as e:
        print(f"カジノ確定エラー({game_key}): {e}")
        return json_resp({"success": False, "error": "サーバーエラーが発生しました。"}, 500)

    if result['success']:
        return json_resp({"success": True, "detail": result['detail'], "bet": result['bet'],
                          "payout": result['payout'], "net": result['net'], "balance": result['balance']})
    return json_resp({"success": False, "error": _CASINO_ERR_MAP.get(result['error'], "実行に失敗しました。"),
                      "code": result['error'], "balance": result.get('balance', 0)}, 400)


@app.post('/api/casino/{game_key}/play')
async def api_casino_play(request: Request, game_key: str):
    """全カジノゲーム共通のプレイAPI。game_key で分岐する。"""
    member_id, err = await _require_member(request)
    if err:
        return err
    public_id = await get_member_public_id(request)
    if public_id and await is_banned_member_public_id(public_id):
        return json_resp({"success": False, "error": "利用できません。"}, 403)

    if not casino_service.get_game(game_key):
        return json_resp({"success": False, "error": "そのゲームは見つかりません。"}, 404)

    body = await get_json_silent(request) or {}
    try:
        bet = int(body.get('bet'))
    except (TypeError, ValueError):
        return json_resp({"success": False, "error": "賭け金は整数で指定してください。"}, 400)
    request_id = str(body.get('request_id') or '').strip()[:64] or None
    choice = body.get('choice') if isinstance(body.get('choice'), dict) else None

    try:
        result = await casino_service.place_bet(member_id, game_key, bet, request_id, choice)
    except Exception as e:
        print(f"カジノ実行エラー({game_key}): {e}")
        return json_resp({"success": False, "error": "サーバーエラーが発生しました。"}, 500)

    if result['success']:
        return json_resp({
            "success": True,
            "duplicate": result['duplicate'],
            "detail": result['detail'],
            "payout": result['payout'],
            "net": result['net'],
            "balance": result['balance'],
        })

    err_map = {
        'unknown_game': "そのゲームは見つかりません。",
        'invalid_bet': "賭け金が範囲外です。",
        'invalid_choice': "賭け方が正しくありません。",
        'insufficient_balance': "ポイントが足りません。",
        'daily_limit': f"本日の損失上限({casino_service.DAILY_LOSS_LIMIT}pt)に達しました。"
                       "日付が変わるとまた遊べます。",
        'cooldown': "操作が速すぎます。少し待ってください。",
        'duplicate_request': "同じ操作がすでに処理されています。",
    }
    return json_resp({
        "success": False,
        "error": err_map.get(result['error'], "実行に失敗しました。"),
        "balance": result['balance'],
    }, 400)






class _OriginAndHeadersMiddleware:
    """① 状態を変えるリクエスト(POST/PUT/PATCH/DELETE)のOriginが自サイト以外なら403(CSRF対策)。
       Origin/Refererが無い(curlやサーバー間通信)ものは通す。ブラウザのクロスサイトPOSTには必ずOriginが付く。
       ② 基本的なセキュリティヘッダーを付ける(nginx等で付けている場合は既存の値を優先)。"""
    _UNSAFE = {'POST', 'PUT', 'PATCH', 'DELETE'}
    _EXEMPT_PREFIX = ('/internal/',)      # 秘密ヘッダーで認証するサーバー間API
    _HEADERS = ((b'x-frame-options', b'SAMEORIGIN'),
                (b'x-content-type-options', b'nosniff'),
                (b'referrer-policy', b'strict-origin-when-cross-origin'),
                (b'strict-transport-security', b'max-age=31536000'))

    def __init__(self, app):
        self.app = app
        self._allowed = {h for h in (self._host_of('//' + ADMIN_HOST) if ADMIN_HOST else '',
                                     self._host_of(MAIN_ORIGIN)) if h}

    @staticmethod
    def _host_of(url: str) -> str:
        """URLからホスト名だけを取り出す(ポート・末尾ドット・IPv6ブラケットを正規化)。"""
        try:
            host = (urlparse(url).hostname or '').lower().rstrip('.')
        except Exception:
            return ''
        return host

    def _origin_ok(self, scope) -> bool:
        hdr = {k: v for k, v in scope.get('headers', [])}
        src = (hdr.get(b'origin') or b'').decode('latin-1').strip()
        if not src:
            ref = (hdr.get(b'referer') or b'').decode('latin-1').strip()
            if not ref:
                # Origin も Referer も無い。ブラウザはクロスサイトのPOSTに必ずOriginを付けるので、
                # ここに来るのは curl やサーバー間通信(および no-referrer 指定)。
                # Sec-Fetch-Site があれば、それで判断する(Refererを消してもcross-siteと分かる)。
                site = (hdr.get(b'sec-fetch-site') or b'').decode('latin-1').strip().lower()
                return site not in ('cross-site', 'same-site')
            src = ref
        if src == 'null':                       # file:// や sandbox の iframe など
            return False
        host = self._host_of(src)
        mine = self._host_of(f"//{(hdr.get(b'host') or b'').decode('latin-1').strip()}")
        return bool(host) and (host == mine or host in self._allowed)

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        if scope['method'] in self._UNSAFE and not scope['path'].startswith(self._EXEMPT_PREFIX) and not self._origin_ok(scope):
            body = b'Forbidden'
            await send({'type': 'http.response.start', 'status': 403, 'headers': [
                (b'content-type', b'text/plain; charset=utf-8'), (b'content-length', str(len(body)).encode())]})
            await send({'type': 'http.response.body', 'body': body})
            return

        async def send_wrapped(msg):
            if msg['type'] == 'http.response.start':
                have = {k.lower() for k, _ in msg.get('headers', [])}
                msg = dict(msg)
                msg['headers'] = list(msg.get('headers', [])) + [(k, v) for k, v in self._HEADERS if k not in have]
            await send(msg)
        await self.app(scope, receive, send_wrapped)


# 全リクエストの入口でDoS対策(BAN判定・DB・セッションより前に動く)。BAN判定・cookie発行(enforce_ban_and_issue_ids)には触れない。
async def _guard_auto_ban(info):
    """security_guard が「明らかに悪意のある送信」(解凍爆弾クラスの画像・桁違いに巨大な本文)を24時間に3回検出した端末を、既存のBANに連携する。
    BANするのは cookie 2本(user_bbs_token / bbs_dev)だけ。IP・端末特徴は対象にしない(共有回線の無関係な人を巻き込まないため)。
    一度入ると、以後は既存のBANと同じ扱い(別の識別子も自動で紐づく)。解除は既存のBAN管理から行う。"""
    await _bind_banned_identity(None, info.get('token'), info.get('dev'), None, reason=f"auto(security_guard): {info.get('reason')}")
    _schedule_revoke_reply_points(None, info.get('token'), info.get('dev'))


security_guard.set_abuse_handler(_guard_auto_ban)
app.add_middleware(_OriginAndHeadersMiddleware)
app.add_middleware(security_guard.GuardMiddleware)
# 最後に追加したものが最も外側になる。重い処理に入る前に、処理中のHTTP数を制限する。
app.add_middleware(HttpConcurrencyLimit, limit=150, max_wait=8.0, max_queue=300)
app = ProxyHeadersMiddleware(app, trusted_hosts="127.0.0.1")


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 8080))
    try:
        import uvloop  # noqa: F401
        _UVICORN_LOOP = 'uvloop'
    except ImportError:
        _UVICORN_LOOP = 'auto'
    try:
        import httptools  # noqa: F401
        _UVICORN_HTTP = 'httptools'
    except ImportError:
        _UVICORN_HTTP = 'auto'
    print(f"[boot] event loop={_UVICORN_LOOP}, http={_UVICORN_HTTP}")
    # workerは1つのままにする。レート制限・在室・WebSocket状態がプロセス内にあり、
    # workerを増やすと状態が分裂して制限がworker数分ゆるくなるため。
    # i3-9100の4コアは非同期I/Oと画像処理の同時実行で活用する。
    # 過負荷時はHttpConcurrencyLimitと各ガードの上限で処理する。
    # uvicornの limit_concurrency は WebSocket や keep-alive 接続も数えて503になるため使わない。
    uvicorn.run(
        app,
        host='0.0.0.0',
        port=port,
        workers=1,
        loop=_UVICORN_LOOP,
        http=_UVICORN_HTTP,
        timeout_keep_alive=65,   # Cloudflare のキープアライブを再利用する
        backlog=256,            # 瞬間的な接続集中を受け止める(待ち行列を過度に大きくしない)
        proxy_headers=True,
        forwarded_allow_ips='127.0.0.1',
        timeout_graceful_shutdown=10,
        ws_per_message_deflate=False,   # WebSocket圧縮を切る(接続ごとのzlib領域のメモリとCPUを節約)
        access_log=False,               # アクセスログ出力を止める(botのアクセスが多いとCPUとjournaldを圧迫する)
        log_level="warning",            # WebSocketの接続・切断などの情報ログを止める(警告・エラーとprintは残る)
    )
