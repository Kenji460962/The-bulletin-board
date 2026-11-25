/* talk-ch クリスマス演出(雪・ガーランド・ON/OFFボタン)
   - 期間内だけ自動で有効。ユーザーは左下の🎄ボタンで切り替え可(localStorageに保存)
   - 確認用: URLに ?xmas=1 を付けると期間外でも表示 */
(function () {
    'use strict';

    // ★ 表示する期間 [月, 日]
    var START = [11, 25];
    var END = [12, 26];
    var KEY = 'talk_ch_xmas';

    var root = document.documentElement;

    function inPeriod() {
        var d = new Date();
        var v = (d.getMonth() + 1) * 100 + d.getDate();
        return v >= START[0] * 100 + START[1] && v <= END[0] * 100 + END[1];
    }
    var forced = /[?&]xmas=1(&|$)/.test(location.search);
    if (!forced && !inPeriod()) return;

    var on = true;
    try { if (localStorage.getItem(KEY) === 'off') on = false; } catch (e) {}
    // 画面がちらつかないよう、色の切り替えは<head>の段階で先に行う
    if (on) root.classList.add('xmas');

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
        ctx.fillStyle = 'rgba(255,255,255,0.92)';
        ctx.strokeStyle = 'rgba(100,130,170,0.5)';   // 明るい背景でも見えるよう薄い縁取り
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

    // 垂れ下がる電飾(100px幅のSVGを横に並べる)
    function buildGarland() {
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

    // ロビーのカウントダウン(12/25 0:00まで。過ぎたらメッセージに切り替え)
    function initCountdown() {
        var box = document.getElementById('xmas-countdown');
        if (!box) return;
        var label = box.querySelector('.xc-label');
        var time = box.querySelector('.xc-time');
        var days = box.querySelector('.xc-days');
        var hms = box.querySelector('.xc-hms');
        function pad(n) { return n < 10 ? '0' + n : '' + n; }
        function tick() {
            if (!on || document.hidden) return;
            var now = new Date();
            var diff = new Date(now.getFullYear(), 11, 25, 0, 0, 0) - now;
            if (diff <= 0) {
                label.textContent = '🎅 Merry Christmas!';
                time.hidden = true;
                return;
            }
            var s = Math.floor(diff / 1000);
            label.textContent = '🎄 クリスマスまで';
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
        root.classList.toggle('xmas', on);
        garland.hidden = !on;
        cv.hidden = !on;
        btn.classList.toggle('off', !on);
        btn.setAttribute('aria-pressed', on ? 'true' : 'false');
        if (on) startSnow(); else stopSnow();
    }

    function init() {
        garland = document.createElement('div');
        garland.id = 'xmas-garland';
        garland.setAttribute('aria-hidden', 'true');

        cv = document.createElement('canvas');
        cv.id = 'xmas-snow';
        cv.setAttribute('aria-hidden', 'true');
        ctx = cv.getContext('2d');

        btn = document.createElement('button');
        btn.type = 'button';
        btn.id = 'xmas-toggle';
        btn.textContent = '🎄';
        btn.title = 'クリスマス演出 ON/OFF';
        btn.setAttribute('aria-label', 'クリスマス演出のON/OFF');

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
