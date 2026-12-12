/* 対戦ゲーム共通デザイン(オセロ・チェス・将棋・人狼)
 * 各テンプレートの </head> 直前で読み込み、元のスタイルを上書きする。
 * 箱や枠で区切らず、余白と文字の強弱で分ける。主役は盤。 */
:root {
    --bg-color: #18191c;
    --panel-bg: #212226;
    --panel-bg2: #2b2d32;
    --border-color: #303136;
    --text-main: #ececee;
    --text-muted: #9c9ea6;
    --accent-color: #5cc4f5;
    --accent-hover: #3fb2ea;
    --danger: #f07a7a;
}

body {
    font-family: 'Inter', 'Hiragino Sans', 'Noto Sans JP', system-ui, sans-serif;
    background: var(--bg-color);
    color: var(--text-main);
    line-height: 1.6;
    -webkit-font-smoothing: antialiased;
}

/* 上部ナビ */
.top-nav { font-size: 13px; margin-bottom: 20px; }
.top-nav a { color: var(--text-muted); text-decoration: none; margin-right: 16px; }
.top-nav a:hover { color: var(--text-main); }

/* 見出し */
h1, .lobby-panel h1 { font-size: 22px; font-weight: 700; line-height: 1.35; margin: 0 0 4px; }
h2, .lobby-panel h2 { font-size: 13px; font-weight: 400; color: var(--text-muted); margin: 0 0 24px; }

/* 土台は箱にしない */
.panel, .game-wrap, .card { background: none; border: 0; border-radius: 0; box-shadow: none; }
.panel, .game-wrap { padding: 0; }
.card { padding-left: 0; padding-right: 0; }

/* 入力欄 */
input[type="text"], .lobby-panel input[type="text"], select {
    background: var(--panel-bg);
    border: 1px solid transparent;
    color: var(--text-main);
    border-radius: 6px;
    padding: 10px 12px;
    font-size: 15px;
}
input[type="text"]:focus, .lobby-panel input[type="text"]:focus, select:focus { outline: none; border-color: var(--accent-color); }

/* ボタン */
button, .btn, .lobby-panel button {
    background: var(--accent-color);
    color: #08223a;
    border: 0;
    border-radius: 6px;
    font-weight: 700;
    padding: 10px 18px;
    cursor: pointer;
}
button:hover, .btn:hover, .lobby-panel button:hover { background: var(--accent-hover); }
button:disabled, .btn:disabled, .lobby-panel button:disabled { background: #3a3c42; color: var(--text-muted); cursor: not-allowed; }
.btn.secondary, .copy-btn, #copy-link-btn { background: var(--panel-bg2); color: var(--text-main); border: 0; }
.btn.secondary:hover, .copy-btn:hover, #copy-link-btn:hover { background: #35373d; }
/* 降参は文字だけ(テンプレートの style 属性を打ち消すため !important) */
#resign-btn { background: none !important; border: 0 !important; color: var(--text-muted) !important; font-weight: 500 !important; text-decoration: underline; text-underline-offset: 4px; }
#resign-btn:hover { color: var(--danger) !important; }
button:focus-visible, .btn:focus-visible, a:focus-visible, .cell:focus-visible, .hand-piece:focus-visible {
    outline: 2px solid var(--accent-color);
    outline-offset: 2px;
}

/* 部屋コード */
.room-code-box {
    background: none;
    border: 0;
    border-bottom: 1px solid var(--border-color);
    border-radius: 0;
    padding: 0 0 10px;
    margin-bottom: 12px;
}
.room-code-box strong, .room-code-box .code { font-size: 18px; letter-spacing: .14em; color: var(--text-main); font-variant-numeric: tabular-nums; }

/* 対局者: 手番の人は名前の前に点 */
.players-box { display: grid; gap: 2px; margin-bottom: 12px; font-size: 14px; }
.player-row { background: none; border: 0; border-radius: 0; box-shadow: none; padding: 3px 0; margin: 0; }
.player-row::before { content: ""; flex: 0 0 auto; width: 6px; height: 6px; margin-right: 8px; border-radius: 50%; }
.player-row.active { box-shadow: none; }
.player-row.active::before { background: var(--accent-color); }
.player-row .player-name { margin-right: auto; }

/* 手番の表示は文字の色だけ */
.turn-indicator, .status-line { background: none; padding: 0; font-size: 15px; font-weight: 700; }
.status-line { margin: 10px 0; }
body.turn-mine .turn-indicator, body.turn-mine .status-line { color: #8fd6fa; }
body.turn-theirs .turn-indicator, body.turn-theirs .status-line { color: #f6a5a5; }

/* game_turn.js が足す部品の枠を外す */
html body.turn-mine .turn-tint { box-shadow: inset 0 0 70px rgba(var(--turn-mine), .14); }
html body.turn-theirs .turn-tint { box-shadow: inset 0 0 70px rgba(var(--turn-theirs), .11); }
body .last-move-box { background: none; border: 0; border-radius: 0; padding: 0; }
body .last-move-box svg { color: rgb(var(--lm)); }
body button.haze-toggle { border: 0; background: var(--panel-bg2); color: var(--text-muted); font-weight: 500; }

/* 盤 */
.board { margin: 14px auto; box-shadow: none; border-radius: 2px; }
.board:has(.cell.light) { border: 0; }

/* 持ち駒(将棋) */
.hand-row { background: none; border: 0; border-radius: 0; padding: 4px 0; }
.hand-piece { border-radius: 4px; }

/* メッセージ・結果 */
.msg, .msg-toast { text-align: center; }
.msg.error, .msg-toast { color: var(--danger); }
.result-banner, .winner-banner, .banner {
    background: none;
    border: 0;
    border-radius: 0;
    font-size: 20px;
    font-weight: 700;
    padding: 8px 0;
}

/* 人狼 */
.label { color: var(--text-muted); font-size: 13px; }
.room-item, .pl { background: none; border: 0; border-bottom: 1px solid var(--border-color); border-radius: 0; }
.room-item:hover { background: var(--panel-bg); }
.pl.me { border-bottom-color: var(--accent-color); }
.phase { font-size: 20px; font-weight: 700; }
.timer { font-variant-numeric: tabular-nums; font-weight: 700; }
#log { background: var(--panel-bg); border: 0; border-radius: 6px; }
.sendbar input { border-radius: 6px; }
