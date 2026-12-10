"""対戦ゲーム共通: 直前の一手の記録と取得。

部屋テーブルには手を入れず、新しい小さな表 game_last_moves に 1部屋1行で保存する。
- 着手時: 部屋の UPDATE より前に save_last_move() を呼ぶ
- state API: attach_last_move() で move_key(盤面の短いハッシュ)を付け、
  クライアントが送ってきた seen と違うときだけ表を読む(普段のポーリングでは読まない)
"""
import hashlib
import json
from datetime import datetime

from game_service import execute_query

_table_ready = False


async def _ensure_table():
    global _table_ready
    if _table_ready:
        return
    await execute_query(
        'CREATE TABLE IF NOT EXISTS game_last_moves ('
        ' game TEXT NOT NULL,'
        ' room_code TEXT NOT NULL,'
        ' data TEXT NOT NULL,'
        ' updated_at TEXT NOT NULL,'
        ' PRIMARY KEY (game, room_code))',
        []
    )
    _table_ready = True


def board_key(board_str):
    """DBに保存されている盤面文字列から、短い識別キーを作る。"""
    return hashlib.blake2s((board_str or '').encode('utf-8'), digest_size=6).hexdigest()


async def save_last_move(game, room_code, new_board_str, move):
    """この手を指した後の盤面(DBに書くのと同じ文字列)と一緒に、手の内容を保存する。
    失敗しても対局は止めない。"""
    try:
        await _ensure_table()
        data = json.dumps({'key': board_key(new_board_str), 'move': move}, separators=(',', ':'))
        await execute_query(
            'INSERT INTO game_last_moves (game, room_code, data, updated_at) VALUES (?,?,?,?) '
            'ON CONFLICT(game, room_code) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at',
            [game, room_code, data, datetime.utcnow().isoformat()]
        )
    except Exception:
        pass


async def attach_last_move(request, game, room_code, board_str, out):
    """state APIの返り値 out に move_key と(必要なときだけ)last_move を足す。"""
    key = board_key(board_str)
    out['move_key'] = key
    if request.query_params.get('seen') == key:
        return out
    move = None
    try:
        await _ensure_table()
        rows = await execute_query(
            'SELECT data FROM game_last_moves WHERE game=? AND room_code=? LIMIT 1',
            [game, room_code]
        )
        if rows:
            saved = json.loads(rows[0]['data'])
            # 今の盤面がこの手の直後の盤面と一致するときだけ返す(競合などで食い違ったら出さない)
            if saved.get('key') == key:
                move = saved.get('move')
    except Exception:
        move = None
    out['last_move'] = move
    return out
