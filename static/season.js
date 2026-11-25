/* talk-ch 季節演出(クリスマス → 新年)
   - 期間内だけ自動で有効。ユーザーは左下のボタンで切り替え可(localStorageに保存)
   - 確認用: URLに ?season=xmas (クリスマス) / ?season=newyear (新年) を付けると期間外でも表示 */
(function () {
    'use strict';

    // ★ 表示する期間(月日を MMDD の数字で)
    var XMAS_START = 1125, XMAS_END = 1226;   // クリスマス演出
    var NY_START = 1230, NY_END = 103;        // 新年演出(12/30〜1/3。年をまたぐ)
    var KEY = 'talk_ch_season';
    var OLD_KEY = 'talk_ch_xmas';   // 旧名(ファイル名変更前に押したON/OFFを引き継ぐ)

    var root = document.documentElement;

    var now0 = new Date();
    var v0 = (now0.getMonth() + 1) * 100 + now0.getDate();
    var season = null;
    if (v0 >= XMAS_START && v0 <= XMAS_END) season = 'xmas';
    else if (v0 >= NY_START || v0 <= NY_END) season = 'newyear';
    var fm = /[?&]season=(xmas|newyear)(&|$)/.exec(location.search);
    if (fm) season = fm[1];
    if (!season) return;
    var ny = season === 'newyear';

    var on = true;
    try { if ((localStorage.getItem(KEY) || localStorage.getItem(OLD_KEY)) === 'off') on = false; } catch (e) {}
    // 画面がちらつかないよう、色の切り替えは<head>の段階で先に行う
    if (on) { root.classList.add('season'); if (ny) root.classList.add('ny'); }

    var reduce = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
    var garland, cv, ctx, btn;
    var flakes = [], W = 0, H = 0, raf = 0, last = 0, resizeTimer = 0;

    function newFlake(initial) {
        return {
            x: Math.random() * W,
            y: initial ? Math.random() * H : -10,
            r: 1 + Math.random() * 2.2,
            vy: 18 + Math.random() * 30,      // 落ちる速さ(px/秒)
            ph: Math.random() * 6.28,
            sw: 10 + Math.random() * 20       // 横ゆれの幅
        };
    }

    function resize() {
        W = window.innerWidth; H = window.innerHeight;
        cv.width = W; cv.height = H;
        var n = Math.max(16, Math.min(40, Math.round(W * H / 32000)));
        while (flakes.length < n) flakes.push(newFlake(true));
        if (flakes.length > n) flakes.length = n;
    }

    function frame(t) {
        raf = requestAnimationFrame(frame);
        if (t - last < 33) return;            // 約30fpsに抑えてCPUを節約
        var dt = Math.min((t - last) / 1000, 0.1);
        last = t;
        ctx.clearRect(0, 0, W, H);
        ctx.beginPath();
        for (var i = 0; i < flakes.length; i++) {
            var f = flakes[i];
            f.y += f.vy * dt;
            f.x += Math.sin(t / 1000 * 0.8 + f.ph) * f.sw * dt;
            if (f.y > H + 10) flakes[i] = f = newFlake(false);
            if (f.x < -10) f.x = W + 10; else if (f.x > W + 10) f.x = -10;
            ctx.moveTo(f.x + f.r, f.y);
            ctx.arc(f.x, f.y, f.r, 0, 6.2832);
        }
        // 明るい背景でも見えるよう薄い縁取り付き(新年は金粉)
        ctx.fillStyle = ny ? 'rgba(255,214,102,0.95)' : 'rgba(255,255,255,0.92)';
        ctx.strokeStyle = ny ? 'rgba(176,116,20,0.55)' : 'rgba(100,130,170,0.5)';
        ctx.lineWidth = 0.8;
        ctx.fill();
        ctx.stroke();
    }

    function startSnow() {
        if (raf || reduce || document.hidden) return;
        last = 0;
        raf = requestAnimationFrame(frame);
    }
    function stopSnow() {
        if (raf) cancelAnimationFrame(raf);
        raf = 0;
        if (ctx) ctx.clearRect(0, 0, W, H);
    }

    // 新年: 提灯を吊るす(100px幅のSVGを横に並べる)
    function buildLanterns() {
        var n = Math.ceil(window.innerWidth / 100) + 1, html = '';
        for (var i = 0; i < n; i++) {
            html += '<svg width="100" height="46" viewBox="0 0 100 46" aria-hidden="true">' +
                '<path d="M0 2H100" stroke="#D4A017" stroke-width="1.6"/>' +
                '<g class="xl ' + (i % 2 ? 'a' : 'b') + '">' +
                '<circle cx="50" cy="22" r="17" fill="#FFCC66" opacity="0.22"/>' +
                '<path d="M50 2V8" stroke="#D4A017" stroke-width="1.2"/>' +
                '<rect x="41" y="8" width="18" height="3" rx="1" fill="#D4A017"/>' +
                '<ellipse cx="50" cy="22" rx="10.5" ry="11.5" fill="#D32F2F"/>' +
                '<ellipse cx="50" cy="22" rx="5" ry="11.5" fill="none" stroke="#8E1B1B" stroke-width="0.8"/>' +
                '<path d="M50 10.5V33.5" stroke="#8E1B1B" stroke-width="0.8"/>' +
                '<ellipse cx="46" cy="17" rx="1.6" ry="3" fill="#fff" opacity="0.35"/>' +
                '<rect x="41" y="33" width="18" height="3" rx="1" fill="#D4A017"/>' +
                '<path d="M46 36V45M50 36V46M54 36V45" stroke="#D4A017" stroke-width="1.1"/>' +
                '</g></svg>';
        }
        garland.innerHTML = html;
    }

    // クリスマス: 垂れ下がる電飾(100px幅のSVGを横に並べる)
    function buildGarland() {
        if (ny) { buildLanterns(); return; }
        var SEG = 100, n = Math.ceil(window.innerWidth / SEG) + 1;
        var colors = ['#ff4d4d', '#ffd54a', '#4cd964', '#4da6ff'];
        var ts = [0.13, 0.38, 0.63, 0.88];
        var html = '';
        for (var i = 0; i < n; i++) {
            html += '<svg width="100" height="28" viewBox="0 0 100 28" aria-hidden="true">' +
                '<path d="M0 2Q50 18 100 2" fill="none" stroke="#2f5d3a" stroke-width="1.6"/>';
            for (var k = 0; k < ts.length; k++) {
                var t = ts[k];
                var x = SEG * t;
                var y = (1 - t) * (1 - t) * 2 + 2 * (1 - t) * t * 18 + t * t * 2;
                var c = colors[(i + k) % 4];
                html += '<g class="xb ' + ((i + k) % 2 ? 'a' : 'b') + '" transform="translate(' + x.toFixed(1) + ' ' + y.toFixed(1) + ')">' +
                    '<circle cy="9" r="8" fill="' + c + '" opacity="0.28"/>' +
                    '<rect x="-1.8" y="0" width="3.6" height="4" rx="1" fill="#2f5d3a"/>' +
                    '<ellipse cy="9" rx="3.3" ry="4.6" fill="' + c + '"/>' +
                    '<ellipse cx="-1" cy="7.6" rx="0.9" ry="1.5" fill="#fff" opacity="0.55"/></g>';
            }
            html += '</svg>';
        }
        garland.innerHTML = html;
    }

    // ロビーのカウントダウン(クリスマス: 12/25 0:00まで / 新年: 1/1 0:00まで。過ぎたらメッセージに切り替え)
    function initCountdown() {
        var box = document.getElementById('season-countdown');
        if (!box) return;
        var label = box.querySelector('.xc-label');
        var time = box.querySelector('.xc-time');
        var days = box.querySelector('.xc-days');
        var hms = box.querySelector('.xc-hms');
        function pad(n) { return n < 10 ? '0' + n : '' + n; }
        function tick() {
            if (!on || document.hidden) return;
            var now = new Date();
            var target = ny
                ? new Date(now.getMonth() === 11 ? now.getFullYear() + 1 : now.getFullYear(), 0, 1, 0, 0, 0)
                : new Date(now.getFullYear(), 11, 25, 0, 0, 0);
            var diff = target - now;
            if (diff <= 0) {
                label.textContent = ny ? '🎍 あけましておめでとうございます' : '🎅 Merry Christmas!';
                time.hidden = true;
                return;
            }
            var s = Math.floor(diff / 1000);
            label.textContent = ny ? '🎍 新年まで' : '🎄 クリスマスまで';
            time.hidden = false;
            days.textContent = Math.floor(s / 86400);
            hms.textContent = pad(Math.floor(s % 86400 / 3600)) + ':' + pad(Math.floor(s % 3600 / 60)) + ':' + pad(s % 60);
        }
        tick();
        setInterval(tick, 1000);
        document.addEventListener('visibilitychange', tick);
    }

    function placeButton() {
        // スレッド画面では下部の入力欄(.footer-area)と重ならない位置にする
        var footer = document.querySelector('.footer-area');
        btn.style.bottom = ((footer ? footer.offsetHeight : 0) + 10) + 'px';
    }

    function apply() {
        root.classList.toggle('season', on);
        root.classList.toggle('ny', on && ny);
        garland.hidden = !on;
        cv.hidden = !on;
        btn.classList.toggle('off', !on);
        btn.setAttribute('aria-pressed', on ? 'true' : 'false');
        if (on) startSnow(); else stopSnow();
    }

    function init() {
        garland = document.createElement('div');
        garland.id = 'season-garland';
        garland.setAttribute('aria-hidden', 'true');

        cv = document.createElement('canvas');
        cv.id = 'season-snow';
        cv.setAttribute('aria-hidden', 'true');
        ctx = cv.getContext('2d');

        btn = document.createElement('button');
        btn.type = 'button';
        btn.id = 'season-toggle';
        btn.textContent = ny ? '🎍' : '🎄';
        btn.title = (ny ? '新年' : 'クリスマス') + '演出 ON/OFF';
        btn.setAttribute('aria-label', (ny ? '新年' : 'クリスマス') + '演出のON/OFF');

        document.body.appendChild(garland);
        document.body.appendChild(cv);
        document.body.appendChild(btn);

        resize();
        buildGarland();
        placeButton();
        apply();
        initCountdown();

        btn.addEventListener('click', function () {
            on = !on;
            try { localStorage.setItem(KEY, on ? 'on' : 'off'); } catch (e) {}
            apply();
        });
        window.addEventListener('resize', function () {
            clearTimeout(resizeTimer);
            resizeTimer = setTimeout(function () { resize(); buildGarland(); placeButton(); }, 150);
        });
        // 別タブを見ている間は止める
        document.addEventListener('visibilitychange', function () {
            if (document.hidden) stopSnow(); else if (on) startSnow();
        });
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})();
