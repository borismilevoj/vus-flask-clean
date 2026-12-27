(() => {
    const p = document.getElementById('vusFloat'),
        g = document.getElementById('vusGrip'),
        s = document.getElementById('vusStatus');

    function move(x, y) {
        p.style.left = Math.max(0, Math.min(x, innerWidth - p.offsetWidth)) + 'px';
        p.style.top = Math.max(0, Math.min(y, innerHeight - p.offsetHeight)) + 'px';
        p.style.right = 'auto';
        p.style.bottom = 'auto'
    }
    try {
        const a = JSON.parse(localStorage.getItem('vus06position'));
        if (a) move(a.x, a.y)
    } catch (e) {}
    let d;
    g.addEventListener('pointerdown', e => {
        const r = p.getBoundingClientRect();
        d = {
            x: e.clientX - r.left,
            y: e.clientY - r.top
        };
        g.setPointerCapture(e.pointerId)
    });
    g.addEventListener('pointermove', e => {
        if (d) move(e.clientX - d.x, e.clientY - d.y)
    });

    function end() {
        if (!d) return;
        d = null;
        try {
            localStorage.setItem('vus06position', JSON.stringify({
                x: p.offsetLeft,
                y: p.offsetTop
            }))
        } catch (e) {}
    }
    g.addEventListener('pointerup', end);
    g.addEventListener('pointercancel', end);
    addEventListener('resize', () => {
        const r = p.getBoundingClientRect();
        move(r.left, r.top)
    });

    function inspect(mode) {
        try {
            const cc = document.getElementById('CrosswordCompilerPuz').CrossWord;
            if (!cc) throw Error('Križanka še ni pripravljena.');
            const selected = cc.Iframe.find('li.Selected');
            const id = selected.length === 1 ? selected.attr('id').replace(/^LI/, '') : null;
            const w = cc.Words[id];
            if (!w) throw Error('Najprej izberi opis gesla.');
            const pattern = w.Squares.map(pos => {
                const [x, y] = pos.split('-').map(Number);
                return cc.Cells[x][y].data('ObjectLetter').text().trim() || '?';
            }).join('');
            const clue = selected.text().trim();
            s.textContent = mode + ': ' + clue + ' | ' + w.Squares.length + ' črk | ' + pattern;
            if (mode === 'Vzorec') {
                const url = new URL('/isci-vzorec', window.location.origin);
                url.searchParams.set('vir', 'vuskandi');
                url.searchParams.set('len', String(w.Squares.length));
                url.searchParams.set('pat', pattern.replace(/\?/g, '_'));
                window.open(url.href, '_blank', 'noopener');
            } else {
                let solution = String(w.solution || '').trim();

                // Fallback: reconstruct solution from XML grid.
                if (!solution) {
                    const xml = new DOMParser().parseFromString(
                        CrosswordPuzzleData, 'text/xml'
                    );

                    const cells = new Map();

                    for (const cell of xml.getElementsByTagNameNS('*', 'cell')) {
                        const x = cell.getAttribute('x');
                        const y = cell.getAttribute('y');
                        const letter = cell.getAttribute('solution');

                        if (letter) {
                            cells.set(x + '-' + y, letter);
                        }
                    }

                    const letters = w.Squares.map(pos =>
                        cells.get(pos) || ''
                    );

                    if (letters.length && letters.every(Boolean)) {
                        solution = letters.join('');
                    }
                }
                if (!solution) throw Error('Rešitev izbranega gesla ni na voljo.');
                const url = new URL('/vuskandi/geslo/' + encodeURIComponent(solution), window.location.origin);
                url.searchParams.set('opis', clue);
                url.searchParams.set('word_id', String(id));
                url.searchParams.set('datum', document.getElementById('vusFloat').dataset.datum);
                url.searchParams.set('vrsta', 'skandinavska');
                window.open(url.href, '_blank', 'noopener');
            }
        } catch (e) {
            s.textContent = e.message;
            alert(e.message);
        }
    }
    document.getElementById('vusDetail').onclick = () => inspect('Razlaga');
    document.getElementById('vusPattern').onclick = () => inspect('Vzorec');
})();