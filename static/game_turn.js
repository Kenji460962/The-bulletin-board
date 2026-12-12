/* 対戦ゲーム共通(オセロ・チェス・将棋)
 * - 自分の番: 画面全体を薄い青 / 相手の番: 薄い赤
 * - 自分の番が回ってきたら、相手が直前に指した手を表示(盤面のマスも強調)
 * 各テンプレートは GameTurn.stateUrl() / take() / tint() / show() / cellClass() を呼ぶだけ。
 */
(function () {
    var css = [
        ':root{--turn-mine:56,189,248;--turn-theirs:248,113,113;--lm:250,204,21;}',
        '.turn-tint{position:fixed;inset:0;pointer-events:none;z-index:9998;opacity:0;transition:opacity .35s ease,background-color .35s ease,box-shadow .35s ease;}',
        'body.turn-mine .turn-tint{opacity:1;background:rgba(var(--turn-mine),.06);box-shadow:inset 0 0 0 2px rgba(var(--turn-mine),.28),inset 0 0 70px rgba(var(--turn-mine),.14);}',
        'body.turn-theirs .turn-tint{opacity:1;background:rgba(var(--turn-theirs),.05);box-shadow:inset 0 0 0 2px rgba(var(--turn-theirs),.22),inset 0 0 70px rgba(var(--turn-theirs),.11);}',
        'body.haze-off .turn-tint{display:none;}',
        'button.haze-toggle{position:fixed;right:12px;bottom:calc(12px + env(safe-area-inset-bottom,0px));z-index:9999;width:auto;margin:0;',
        'padding:7px 14px;font-size:12px;line-height:1.4;border-radius:999px;background:#212226;color:#f2f2f4;border:1px solid #393b42;cursor:pointer;}',
        'button.haze-toggle:hover{background:#2b2d32;}',
        '.last-move-box{display:none;align-items:center;gap:8px;margin:0 0 10px;padding:8px 12px;border-radius:8px;font-size:14px;',
        'background:rgba(var(--lm),.12);border:1px solid rgba(var(--lm),.45);color:inherit;}',
        '.last-move-box.show{display:flex;}',
        '.last-move-box svg{flex:0 0 auto;width:18px;height:18px;}',
        '.last-move-box .lm-label{opacity:.75;font-size:12px;white-space:nowrap;}',
        '.last-move-box .lm-text{font-weight:700;}',
        '.cell.lm-from::before,.cell.lm-to::before{content:"";position:absolute;inset:0;pointer-events:none;}',
        '.cell.lm-from::before{background:rgba(var(--lm),.22);}',
        '.cell.lm-to::before{background:rgba(var(--lm),.30);box-shadow:inset 0 0 0 3px rgba(var(--lm),.95);}',
        '@media (prefers-reduced-motion:reduce){.turn-tint{transition:none;}}'
    ].join('');
    var style = document.createElement('style');
    style.textContent = css;
    document.head.appendChild(style);

    var tintEl = null;
    function ensureTint() {
        if (!tintEl && document.body) {
            tintEl = document.createElement('div');
            tintEl.className = 'turn-tint';
            tintEl.setAttribute('aria-hidden', 'true');
            document.body.appendChild(tintEl);
        }
    }

    var hazeOn = true;
    try { hazeOn = localStorage.getItem('turnHaze') !== 'off'; } catch (e) {}
    var toggleEl = null;
    function applyHaze() {
        document.body.classList.toggle('haze-off', !hazeOn);
        if (toggleEl) {
            toggleEl.textContent = 'もや: ' + (hazeOn ? 'オン' : 'オフ');
            toggleEl.setAttribute('aria-pressed', String(hazeOn));
        }
    }
    function ensureToggle() {
        if (toggleEl) return;
        toggleEl = document.createElement('button');
        toggleEl.type = 'button';
        toggleEl.className = 'haze-toggle';
        toggleEl.addEventListener('click', function () {
            hazeOn = !hazeOn;
            try { localStorage.setItem('turnHaze', hazeOn ? 'on' : 'off'); } catch (e) {}
            applyHaze();
        });
        document.body.appendChild(toggleEl);
        applyHaze();
    }

    var seenKey = null;     // サーバーから last_move を受け取った盤面のキー
    var lastMove = null;    // その盤面に対応する直前の一手

    // 曲線の矢印アイコン(絵文字は使わない)
    var ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        + '<path d="M4 17C6 9.5 11 6.5 18 7"/><path d="M14.5 3.5C16 5 17 6 18 7C17 8 16 9 14.5 10.5"/></svg>';

    window.GameTurn = {
        /* state APIのURLに、すでに受け取った盤面キーを付ける(同じ盤面ならサーバーは表を読まない) */
        stateUrl: function (base) {
            if (!seenKey) return base;
            return base + (base.indexOf('?') < 0 ? '?' : '&') + 'seen=' + encodeURIComponent(seenKey);
        },
        /* state APIの返り値から直前の一手を取り出す(返ってこなかったときは前回のものを使う) */
        take: function (data) {
            if (data && Object.prototype.hasOwnProperty.call(data, 'last_move')) {
                lastMove = data.last_move || null;
                seenKey = data.move_key || null;
            }
            return lastMove;
        },
        /* 'mine' / 'theirs' / null(観戦・待機・終局) */
        tint: function (mode) {
            ensureTint();
            var b = document.body;
            if (!b) return;
            if (mode) ensureToggle();
            b.classList.toggle('turn-mine', mode === 'mine');
            b.classList.toggle('turn-theirs', mode === 'theirs');
        },
        modeOf: function (status, turn, myColor) {
            if (status !== 'playing' || !myColor) return null;
            return turn === myColor ? 'mine' : 'theirs';
        },
        /* 相手の手(観戦者には直前の手)を見せるべきか */
        visible: function (move, myColor) {
            return !!(move && (!myColor || move.by !== myColor));
        },
        /* 表示欄に文字を出す。text が空なら隠す */
        show: function (boxId, label, text) {
            var box = document.getElementById(boxId);
            if (!box) return;
            if (!text) { box.classList.remove('show'); box.innerHTML = ''; return; }
            box.innerHTML = ICON + '<span class="lm-label"></span><span class="lm-text"></span>';
            box.querySelector('.lm-label').textContent = label;
            box.querySelector('.lm-text').textContent = text;
            box.classList.add('show');
        },
        /* 盤面の (r, c) に付けるクラス */
        cellClass: function (move, myColor, r, c) {
            if (!this.visible(move, myColor)) return '';
            if (move.tr === r && move.tc === c) return 'lm-to';
            if (move.r === r && move.c === c) return 'lm-to';
            if (!move.drop && move.fr === r && move.fc === c) return 'lm-from';
            return '';
        }
    };
})();
