// BeRich Dashboard Scripts - WebSocket Real-time Updates

// One formatter per precision, made once. toLocaleString() builds a new one on
// every call, and a live update formats a few hundred figures.
const usdFormatters = new Map();
function usdNumber(value, decimals = 2) {
    let formatter = usdFormatters.get(decimals);
    if (!formatter) {
        formatter = new Intl.NumberFormat('en-US', {
            minimumFractionDigits: decimals, maximumFractionDigits: decimals,
        });
        usdFormatters.set(decimals, formatter);
    }
    return formatter.format(value);
}
const clockFormat = new Intl.DateTimeFormat('ko-KR', {
    hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
});

// CSS class for a P&L figure. Zero is neither a gain nor a loss: anything
// that would print as 0.00 gets no colour (same rule as the `tone` filter).
function pnlTone(value, epsilon = 0.005) {
    if (!Number.isFinite(value) || Math.abs(value) < epsilon) return '';
    return value > 0 ? 'positive' : 'negative';
}

// Short form of a large figure: $123.5K, -$2.14M, 6.70B.
// Mirrors _compact_number() in app.py.
function compactNumber(value, prefix = '', signed = false) {
    const magnitude = Math.abs(value);
    let body = Math.round(magnitude).toLocaleString('en-US');
    for (const [limit, unit, digits] of [[1e3, 'K', 1], [1e6, 'M', 2], [1e9, 'B', 2], [1e12, 'T', 2]]) {
        // step up where the unit below would round to a thousand
        if (magnitude >= limit * 0.9995) body = (magnitude / limit).toFixed(digits) + unit;
    }
    const sign = value < 0 ? '-' : (signed && value > 0 ? '+' : '');
    return sign + prefix + body;
}

// A figure for a slot that holds maxChars on a 320px phone: as is when it
// fits, else the full figure for desktop plus a compact one for phones
// (swapped by CSS). Mirrors the `fit` template filter. Returns HTML.
function fitNumber(full, value, maxChars, prefix = '', signed = false) {
    const text = String(full).trim();
    if (!Number.isFinite(value) || text.length <= maxChars) return text;
    const short = compactNumber(value, prefix, signed);
    if (short.length >= text.length) return text;
    return `<span class="n-full">${text}</span><span class="n-short">${short}</span>`;
}

function rsiText(value) {
    if (value === null || value === undefined || value === '') return '-';
    const n = Number(value);
    return n >= 99.95 ? '100' : n.toFixed(1);
}

// A FastAPI validation error as a sentence a person can act on. The raw
// form read "Value error, date_range_invalid: end_date must be after
// start_date" or "String should have at least 1 character".
function validationMessage(detail) {
    if (!Array.isArray(detail)) return String(detail || '');
    const words = name => String(name).replace(/_/g, ' ').replace(/\brsi\b/g, 'RSI');
    const sentence = text => text.charAt(0).toUpperCase() + text.slice(1);
    const seen = new Set();
    return detail.map(d => {
        let msg = String((d && d.msg) || d);
        const loc = d && Array.isArray(d.loc) ? d.loc.filter(p => typeof p === 'string' && p !== 'body') : [];
        const field = loc.length ? words(loc[loc.length - 1]) : '';
        if (/^Value error,/i.test(msg)) {
            // Our own checks: drop the prefix and the machine code, keep the reason
            msg = msg.replace(/^Value error,\s*/i, '').replace(/^[a-z_]+:\s*/, '');
            msg = msg.replace(/\b[a-z]+(?:_[a-z]+)+\b/g, words);
        } else if (field) {
            if (/at least 1 character|Field required/i.test(msg)) msg = `${field} is required`;
            else if (/valid (number|integer)|unable to parse/i.test(msg)) msg = `${field} must be a number`;
            else msg = msg.replace(/^(Input|String|Value)\b/, field);
        }
        return sentence(msg);
    }).filter(m => !seen.has(m) && seen.add(m)).join('. ');
}

class DashboardWebSocket {
    constructor() {
        this.ws = null;
        this.reconnectAttempts = 0;
        this.reconnectDelay = 3000;
        this.maxReconnectDelay = 30000;
        this.reconnectTimer = null;
        this.pingInterval = null;
        this.isConnected = false;
    }

    connect() {
        // A pending reconnect timer and the resume handler can both land
        // here; never open a second socket alongside a live one
        if (this.ws && this.ws.readyState <= WebSocket.OPEN) return;
        const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
        const wsUrl = `${protocol}//${window.location.host}/ws`;

        console.log('Connecting to WebSocket:', wsUrl);

        // The page is drawn as "connecting". A socket that has not opened
        // after a few seconds is a lost connection, not a slow one.
        if (!this.connectDeadline) {
            this.connectDeadline = setTimeout(() => {
                if (!this.isConnected) this.updateConnectionStatus(false);
            }, 4000);
        }

        try {
            this.ws = new WebSocket(wsUrl);

            this.ws.onopen = () => {
                console.log('WebSocket connected');
                this.isConnected = true;
                this.reconnectAttempts = 0;
                this.updateConnectionStatus(true);
                this.startPing();
            };

            this.ws.onmessage = (event) => {
                this.handleMessage(event.data);
            };

            this.ws.onclose = (event) => {
                console.log('WebSocket closed:', event.code, event.reason);
                this.isConnected = false;
                this.updateConnectionStatus(false);
                this.stopPing();
                this.scheduleReconnect();
            };

            this.ws.onerror = (error) => {
                console.error('WebSocket error:', error);
                this.updateConnectionStatus(false);
            };
        } catch (error) {
            console.error('Failed to create WebSocket:', error);
            this.scheduleReconnect();
        }
    }

    handleMessage(data) {
        try {
            if (data === 'pong') return;

            const message = JSON.parse(data);

            if (message.type === 'init' || message.type === 'tick' || message.type === 'update') {
                this.liveAt = Date.now();
                this.updateDashboard(message.data);
            }
        } catch (error) {
            console.error('Error handling message:', error);
        }
    }

    updateDashboard(data) {
        if (!data) return;
        if (data.rsi_thresholds) this.rsiThresholds = data.rsi_thresholds;
        if (data.symbol_names) this.symbolNames = data.symbol_names;

        // Update balance cards
        this.updateBalances(data);

        // Update positions table
        if (data.positions) {
            this.updatePositionsTable(data.positions);
        }

        this.refreshLiveParts();
        if (data.risk_alerts) this.updateRiskCard(data.risk_alerts);
        if (data.buy_candidates) this.updateCandidates('buy', data.buy_candidates);
        if (data.sell_candidates) this.updateCandidates('sell', data.sell_candidates);

        if (data.decisions) this.updateActivity(data.decisions);
        if ('trading_paused' in data && typeof syncPauseState === 'function') syncPauseState(data.trading_paused);
        if ('last_trade' in data) {
            this.refreshRecentTrades(data.last_trade);
            this.noticeNewTrade(data.last_trade);
        }

        // Update RSI grid
        if (data.rsi_values) {
            this.updateRSIGrid(data.rsi_values, data.rsi_prices || {}, data.rsi_thresholds || {});
        }

        // Update status bar
        this.updateStatusBar(data);

        // Update system status
        if (data.system_status) {
            this.updateSystemStatus(data.system_status);
        }

        // Update last update time
        if (data.last_update) {
            this.updateLastUpdateTime(data.last_update);
        }
    }

    updateBalances(data) {
        // KRW Balance
        const krwBalance = document.getElementById('balance-krw');
        if (krwBalance && data.balance_krw !== undefined) {
            krwBalance.textContent = this.formatKRW(data.balance_krw);
        }

        const krwCash = document.getElementById('cash-krw');
        if (krwCash && data.cash_krw !== undefined) {
            krwCash.textContent = this.formatKRW(data.cash_krw);
        }

        const krwPnl = document.getElementById('pnl-krw');
        if (krwPnl && data.pnl_krw !== undefined) {
            krwPnl.textContent = this.formatKRW(data.pnl_krw, true);
            krwPnl.className = `value small ${pnlTone(data.pnl_krw, 0.5)}`;
        }

        // USD Balance
        const usdBalance = document.getElementById('balance-usd');
        if (usdBalance && data.balance_usd !== undefined) {
            usdBalance.textContent = this.formatUSD(data.balance_usd);
        }

        // Buying Power (KIS 주문가능금액, null when unknown) and Cash (예수금)
        // are shown side by side
        const buyingPowerText = data.buying_power_usd == null
            ? '—' : this.formatUSD(data.buying_power_usd);
        for (const id of ['buying-power-usd', 'hero-buying-power']) {
            const el = document.getElementById(id);
            if (el && data.buying_power_usd !== undefined) el.textContent = buyingPowerText;
        }
        for (const id of ['cash-usd', 'hero-cash']) {
            const el = document.getElementById(id);
            if (el && data.cash_usd !== undefined) el.textContent = this.formatUSD(data.cash_usd);
        }
        // Buying Power's parts: orderable 예수금 + reusable sale proceeds
        if (data.buying_power_proceeds_usd !== undefined) {
            const cashPart = data.buying_power_cash_usd;
            const salesPart = data.buying_power_proceeds_usd;
            const parts = document.getElementById('buying-power-parts');
            if (parts) {
                parts.hidden = cashPart == null || salesPart == null;
                const c = document.getElementById('bp-cash-part');
                const s = document.getElementById('bp-sales-part');
                if (c && cashPart != null) c.textContent = this.formatUSD(cashPart);
                if (s && salesPart != null) s.textContent = this.formatUSD(salesPart);
            }
            const heroSales = document.getElementById('hero-bp-sales');
            if (heroSales) {
                heroSales.hidden = salesPart == null;
                const v = document.getElementById('hero-bp-sales-value');
                if (v && salesPart != null) v.textContent = this.formatUSD(salesPart);
            }
        }

        const usdPnl = document.getElementById('pnl-usd');
        if (usdPnl && data.pnl_usd !== undefined) {
            usdPnl.textContent = this.formatUSD(data.pnl_usd, true, 2, true);
            usdPnl.className = `value small ${pnlTone(data.pnl_usd)}`;
        }

        const usdPnlPct = document.getElementById('pnl-usd-pct');
        if (usdPnlPct && data.pnl_usd !== undefined && data.balance_usd) {
            const pct = data.pnl_usd / data.balance_usd * 100;
            usdPnlPct.textContent = `${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%`;
            usdPnlPct.className = pnlTone(data.pnl_usd);
        }

        const stickyUsdPnl = document.getElementById('sticky-pnl-usd');
        if (stickyUsdPnl && data.pnl_usd !== undefined) {
            stickyUsdPnl.textContent = this.formatUSD(data.pnl_usd, true, 2, true);
            stickyUsdPnl.className = `sticky-value ${pnlTone(data.pnl_usd)}`;
        }

        // Mobile hero summary (mirrors the desktop cards above)
        const heroBalance = document.getElementById('hero-balance');
        if (heroBalance && data.balance_usd !== undefined) {
            heroBalance.textContent = this.formatUSD(data.balance_usd);
        }

        const heroPnl = document.getElementById('hero-pnl');
        if (heroPnl && data.pnl_usd !== undefined) {
            heroPnl.textContent = this.formatUSD(data.pnl_usd, true, 2, true);
            const sign = pnlTone(data.pnl_usd);
            heroPnl.className = `hero-stat-value ${sign}`;
            const heroPnlPct = document.getElementById('hero-pnl-pct');
            if (heroPnlPct && data.balance_usd) {
                const pct = data.pnl_usd / data.balance_usd * 100;
                heroPnlPct.textContent = `${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%`;
                heroPnlPct.className = sign;
            }
        }

        // Today's change: live balance against the day-start value the
        // server rendered (the value at midnight KST, deposits excluded)
        reloadIfDayChanged(data.day);
        const base = parseFloat((document.getElementById('day-base') || {dataset: {}}).dataset.dayBase);
        if (Number.isFinite(base) && base > 0 && data.balance_usd > 0) {
            const change = data.balance_usd - base;
            const pct = change / base * 100;
            const cls = change > 0 ? 'positive' : (change < 0 ? 'negative' : '');
            document.querySelectorAll('[data-day-change]').forEach(el => {
                el.hidden = false;
                el.classList.remove('positive', 'negative');
                if (cls) el.classList.add(cls);
                const amt = el.querySelector('[data-day-amt]');
                const pc = el.querySelector('[data-day-pct]');
                if (amt) amt.textContent = this.formatUSD(change, true);
                if (pc) pc.textContent = `(${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%)`;
            });
        }
    }

    updatePositionsTable(positions) {
        const tbody = document.querySelector('#positions-table tbody');
        if (!tbody) return;

        const count = document.getElementById('positions-count');
        if (count) count.textContent = positions.length;
        document.querySelectorAll('[data-position-count]').forEach(el => {
            el.textContent = `${positions.length} position${positions.length === 1 ? '' : 's'}`;
        });

        if (positions.length === 0) {
            this._setList(tbody, '<tr><td colspan="6" class="empty">No positions</td></tr>');
            return;
        }

        const drawn = this._setList(tbody, positions.map(pos => {
            const symbol = String(pos.symbol || '');
            const escapedSymbol = this.escapeHTML(symbol);
            const href = `/symbol/${encodeURIComponent(symbol)}`;
            const krx = String(pos.market || '').toUpperCase() === 'KRX';
            const qty = Number(pos.quantity) || 0;
            const value = qty * (Number(pos.current_price) || 0);
            const pnl = Number(pos.pnl) || 0;
            return `
                <tr class="position-row" data-href="${href}"
                    data-symbol="${escapedSymbol}" data-pnl="${pos.pnl_pct}" data-rsi="${pos.rsi != null ? pos.rsi : ''}" data-price="${pos.current_price != null ? pos.current_price : ''}" data-value="${value}"
                    tabindex="0" role="link">
                    <td data-label="Symbol" class="full-width"><a href="${href}" class="sym-badge">${escapedSymbol}</a>${pos.traded === false
                        ? '<span class="pos-untraded" title="No strategy trades it: no sells and no stop loss">Not traded</span>'
                        : `${pos.on_hold
                            ? '<span class="pos-untraded" title="The price jumped and may be a split: no orders and no stop loss until KIS confirms it">On hold</span>'
                            : this.nameTag(pos.symbol)}<span class="sym-name pos-market">${this.escapeHTML(pos.market || '')}</span>`}</td>
                    <td data-label="Price">${this.formatPrice(pos.current_price, pos.market)}</td>
                    <td data-label="Value"><span class="pos-main">${krx ? fitNumber(Math.round(value).toLocaleString('en-US'), value, 7) : fitNumber(this.formatUSD(value, false, 0), value, 7, '$')}</span><span class="pos-sub">${qty.toLocaleString('en-US')} sh</span></td>
                    <td data-label="P&L" class="${pnlTone(pos.pnl_pct)}"><span class="pos-main">${pos.pnl_pct >= 0 ? '+' : ''}${pos.pnl_pct.toFixed(1)}%</span><span class="pos-sub">${krx ? fitNumber((pnl > 0 ? '+' : '') + Math.round(pnl).toLocaleString('en-US'), pnl, 10, '', true) : fitNumber(this.formatUSD(pnl, true), pnl, 10, '$', true)}</span></td>
                    <td data-label="RSI" class="${this.getRSIClass(pos.rsi, pos.symbol)}">
                        ${rsiText(pos.rsi)}
                    </td>
                    <td data-label="Stage" class="tl">${this.renderStageCell(pos)}</td>
                </tr>
            `;
        }).join(''));

        if (drawn) this.sortPositions();
    }

    renderStageCell(pos) {
        const buyStage = pos.buy_stage || 0;
        const sellStage = pos.sell_stage || 0;
        const maxBuy = pos.max_buy_stages || 3;
        const maxSell = pos.max_sell_stages || 3;
        const buyReset = this.escapeHTML(pos.buy_stage_reset_remaining || '-');
        const sellReset = this.escapeHTML(pos.sell_stage_reset_remaining || '-');
        const dots = (stage, max) => Array.from({length: max}, (_, i) =>
            `<span class="stage-dot ${i < stage ? 'filled' : ''}"></span>`
        ).join('');

        return `
            <span class="stage-mini" aria-hidden="true"><span class="b${buyStage ? ' on' : ''}">B${buyStage}</span><span class="s${sellStage ? ' on' : ''}">S${sellStage}</span></span>
            <div class="stage-stack">
                <div class="stage-line">
                    <span class="stage-kind">B</span>
                    <span class="stage-count">${buyStage}/${maxBuy}</span>
                    <div class="stage-bar">${dots(buyStage, maxBuy)}</div>
                    <span class="stage-reset">${buyReset}</span>
                </div>
                <div class="stage-line sell">
                    <span class="stage-kind">S</span>
                    <span class="stage-count">${sellStage}/${maxSell}</span>
                    <div class="stage-bar">${dots(sellStage, maxSell)}</div>
                    <span class="stage-reset">${sellReset}</span>
                </div>
            </div>
        `;
    }

    // Display name a user gave the symbol (005930 → 삼성전자), if any
    nameTag(symbol, tag = 'span') {
        const name = (this.symbolNames || {})[String(symbol).toUpperCase()];
        return name ? `<${tag} class="sym-name">${this.escapeHTML(name)}</${tag}>` : '';
    }

    // Redraw a list only when it reads differently: an update comes every
    // few seconds, and replacing the links each time drops the focus and
    // the press of whoever is on one. Says whether it redrew.
    _setList(list, html) {
        if (!list || list._html === html) return false;
        list._html = html;
        list.innerHTML = html;
        return true;
    }

    // Near Stop Loss (same rows as index.html); gone when nothing is near
    updateRiskCard(alerts) {
        const card = document.getElementById('risk-card');
        if (!card) return;
        card.hidden = !alerts.length;
        const count = card.querySelector('.count');
        if (count) count.textContent = alerts.length;
        this._setList(document.getElementById('risk-list'), alerts.map(a => {
            const past = a.distance <= 0;
            return `
                <a class="risk-row${past ? ' past' : ''}" href="/symbol/${encodeURIComponent(a.symbol)}">
                    <span class="sym-badge">${this.escapeHTML(a.symbol)}</span>
                    <span class="risk-pnl negative">${a.pnl_pct >= 0 ? '+' : ''}${a.pnl_pct.toFixed(1)}%</span>
                    <span class="risk-note">${past ? '<b>Past stop</b>' : `<b>${a.distance.toFixed(1)}%p</b> to stop`} <span class="risk-line">${Number(a.stop_loss_pct)}%</span></span>
                </a>`;
        }).join(''));
    }

    updateCandidates(side, items) {
        const list = document.getElementById(`${side}-candidates`);
        if (!list) return;
        const count = list.parentElement.querySelector('.count');
        if (count) { count.textContent = items.length; count.hidden = !items.length; }
        this._setList(list, items.length ? items.map(c => `
                <a class="signal-item two-col" href="/symbol/${encodeURIComponent(c.symbol)}">
                    <span class="sym-badge">${this.escapeHTML(c.symbol)}</span>
                    <span class="signal-tag ${side}"><span class="cand-rsi-label">RSI </span>${Number(c.rsi).toFixed(1)}</span>
                </a>`).join('') : '<div class="empty-state">None right now</div>');
    }

    updateActivity(items) {
        const list = document.getElementById('activity-list');
        if (!list) return;
        const tags = {order: 'ORDER', blocked: 'HOLD', rejected: 'REJECTED'};
        const all = document.getElementById('activity-all');
        if (all) all.hidden = items.length <= 4;
        if (!items.length) {
            this._setList(list, '<li class="empty-state">No activity yet</li>');
            return;
        }
        const link = sym => `<a href="/symbol/${encodeURIComponent(sym)}">${this.escapeHTML(sym)}</a>`;
        this._setList(list, items.map(d => {
            // One reason shared by several symbols arrives folded into one entry
            const syms = Array.isArray(d.symbols) && d.symbols.length ? d.symbols : [d.symbol];
            const multi = syms.length > 1;
            return `
            <li class="activity-item">
                <span class="activity-time">${this.escapeHTML(String(d.time).slice(11, 16))}</span>
                ${multi
                    ? `<span class="sym-badge activity-multi">${syms.length} symbols</span>`
                    : `<a class="sym-badge" href="/symbol/${encodeURIComponent(d.symbol)}">${this.escapeHTML(d.symbol)}</a>`}
                <span class="activity-tag ${this.escapeHTML(d.outcome)} ${this.escapeHTML(d.action)}">${tags[d.outcome] || ''}</span>
                <span class="activity-detail">${this.escapeHTML(d.detail)}</span>
                ${multi ? `<span class="activity-syms">${syms.slice(0, 5).map(link).join('')}${syms.length > 5 ? `<span class="activity-more">+${syms.length - 5}</span>` : ''}</span>` : ''}
            </li>`;
        }).join(''));
    }

    sortPositions() {
        const tbody = document.querySelector('#positions-table tbody');
        if (!tbody) return;
        const key = this._sortValue('positions-sort', 'pnl');
        const dir = this._sortDir('positions-sort-dir');
        const rows = Array.from(tbody.querySelectorAll('.position-row'));
        this._applySort(rows, key, dir, tbody);
    }

    _sortValue(id, fallback) {
        const el = document.getElementById(id);
        return el ? el.value : fallback;
    }

    _sortDir(id) {
        const el = document.getElementById(id);
        return el && el.dataset.dir === 'desc' ? 'desc' : 'asc';
    }

    _applySort(items, key, dir, container) {
        if (items.length < 2) return;
        const mult = dir === 'desc' ? -1 : 1;
        const num = v => { const n = parseFloat(v); return Number.isFinite(n) ? n : null; };
        items.sort((a, b) => {
            if (key === 'symbol') {
                return (a.dataset.symbol || '').localeCompare(b.dataset.symbol || '') * mult;
            }
            // numeric keys ('rsi' | 'price' | 'pnl' | 'value') — missing values always last
            const av = num(a.dataset[key]);
            const bv = num(b.dataset[key]);
            if (av === null && bv === null) return 0;
            if (av === null) return 1;
            if (bv === null) return -1;
            return (av - bv) * mult;
        });
        items.forEach(item => container.appendChild(item));
    }

    updateRSIGrid(rsiValues, rsiPrices, rsiThresholds = {}) {
        const grid = document.querySelector('.rsi-grid');
        if (!grid) return;

        const symbols = Object.keys(rsiValues);
        const count = document.getElementById('rsi-count');
        if (count) count.textContent = symbols.length;
        if (symbols.length === 0) {
            this._setList(grid, '<p class="empty">No RSI data</p>');
            return;
        }

        // Positions table is refreshed just before this, so its rows are the
        // current holdings.
        const held = new Set(
            Array.from(document.querySelectorAll('#positions-table .position-row'))
                .map(row => row.dataset.symbol)
        );

        const drawn = this._setList(grid, symbols.map(symbol => {
            const rsi = rsiValues[symbol];
            const priceInfo = rsiPrices[symbol] || {};
            const price = priceInfo.price;
            const market = priceInfo.market;
            const escapedSymbol = this.escapeHTML(symbol);
            const href = `/symbol/${encodeURIComponent(symbol)}`;
            // Same bands as the server's near_buy()/near_sell(): within 5 of
            // the first rung. 30/70 are the ladder defaults until the bot syncs.
            const levels = rsiThresholds[symbol] || {};
            const nearBuy = rsi != null && rsi <= (levels.buy_1 ?? 30) + 5;
            const nearSell = rsi != null && rsi >= (levels.sell_1 ?? 70) - 5;

            return `
                <a class="rsi-item ${held.has(symbol) ? 'held' : ''} ${nearBuy ? 'near-buy' : ''}${nearSell ? 'near-sell' : ''}" href="${href}"
                   data-symbol="${escapedSymbol}" data-rsi="${rsi}" data-price="${price != null ? price : ''}">
                    <div class="rsi-left">
                        <div class="rsi-symbol">${escapedSymbol}</div>
                        ${this.nameTag(symbol, 'div')}
                        <div class="rsi-price">${price ? this.formatPrice(price, market) : ''}</div>
                    </div>
                    <span class="rsi-value ${this.getRSIClass(rsi, symbol)}">${rsi != null ? Number(rsi).toFixed(1) : '-'}</span>
                </a>
            `;
        }).join(''));

        if (drawn) this.sortRSIGrid();
    }

    sortRSIGrid() {
        const grid = document.querySelector('.rsi-grid');
        if (!grid) return;
        const key = this._sortValue('rsi-sort', 'rsi');
        const dir = this._sortDir('rsi-sort-dir');
        const items = Array.from(grid.querySelectorAll('.rsi-item'));
        this._applySort(items, key, dir, grid);
    }

    updateStatusBar(data) {
        // Bot status
        if (data.bot_status) {
            const statusSpan = document.getElementById('bot-run-status') || document.querySelector('.status-bar .status');
            if (statusSpan) {
                const botStatus = data.bot_status.running ? 'running' : 'stopped';
                statusSpan.className = `pill status bot-status ${botStatus}`;
                statusSpan.setAttribute('aria-label', `Bot ${botStatus}`);
                statusSpan.title = `Bot ${botStatus}`;
                statusSpan.innerHTML = '<span class="bot-status-dot" aria-hidden="true"></span><span class="bot-status-label">BOT</span>';
            }

            const modeSpan = document.getElementById('bot-mode-status') || document.querySelector('.status-bar .mode');
            if (modeSpan) {
                const isPaper = data.bot_status.paper_trading;
                modeSpan.textContent = isPaper ? 'P' : 'R';
                modeSpan.className = `pill mode ${data.bot_status.paper_trading ? 'paper' : 'real'}`;
                modeSpan.setAttribute('aria-label', isPaper ? 'Paper trading' : 'Real trading');
                modeSpan.title = isPaper ? 'Paper' : 'Real';
            }

            const warmupSpan = document.getElementById('bot-warmup-status') || document.querySelector('.status-bar .warmup');
            if (warmupSpan) {
                if (data.bot_status.warmup_remaining) {
                    warmupSpan.textContent = `${data.bot_status.warmup_remaining}`;
                    warmupSpan.setAttribute('aria-label', `Warmup ${data.bot_status.warmup_remaining} remaining`);
                    warmupSpan.hidden = false;
                } else {
                    warmupSpan.hidden = true;
                }
            }
        }
    }

    updateSystemStatus(status) {
        // On its own: PAUSED comes from the pause button (showPauseState)
        const auto = document.getElementById('sys-auto');
        if (auto) {
            auto.dataset.on = status.auto_trading_enabled ? '1' : '0';
            showPauseState(document.getElementById('pause-btn').classList.contains('paused'));
        }
        // [chip id, healthy?, text when healthy, text when not]
        [
            ['sys-api', status.api_connected, 'OK', 'ERR'],
            ['sys-account', status.account_tradable, 'OK', 'N/A'],
            ['sys-data', status.data_collection_ok, 'OK', 'ERR'],
        ].forEach(([id, ok, yes, no]) => {
            const chip = document.getElementById(id);
            if (!chip) return;
            chip.classList.toggle('ok', !!ok);
            chip.classList.toggle('bad', !ok);
            const value = chip.querySelector('b');
            if (value) value.textContent = ok ? yes : no;
        });
        const alert = document.getElementById('sys-alert');
        if (alert) {
            const message = status.error_message || '';
            if (alert.textContent !== message) alert.textContent = message;
            alert.hidden = !message;
        }
        const lastPrice = document.getElementById('last-price-update');
        if (lastPrice) lastPrice.textContent = status.last_price_update || '-';
        const lastRun = document.getElementById('last-strategy-run');
        if (lastRun) lastRun.textContent = status.last_strategy_run || '-';
    }

    updateLastUpdateTime(lastUpdate) {
        const date = new Date(lastUpdate);
        const formattedTime = Number.isNaN(date.getTime())
            ? (lastUpdate || 'N/A')
            : clockFormat.format(date);
        // Header timestamp was removed; keep the desktop sticky-pnl "Last" in sync.
        const updateTime = document.getElementById('last-update-time') || document.querySelector('.update-time');
        if (updateTime) updateTime.textContent = `Last: ${formattedTime}`;
        const stickyLast = document.getElementById('sticky-last-update');
        if (stickyLast) stickyLast.textContent = formattedTime;
    }

    // Recent Trades is drawn by the server. When a fill arrives while the
    // dashboard is open, the update names a newer trade than the card
    // holds: fetch the page again and take just that card's rows from it.
    // Asked once per trade, so a key the page can never match cannot loop.
    // After a failure the next try waits half a minute: updates come every
    // few seconds, and each one used to load the whole page again.
    refreshRecentTrades(key) {
        const card = document.querySelector('.recent-trades-card');
        if (!card || !key || key === card.dataset.lastTrade || key === this.tradeKeyAsked) return;
        if (Date.now() < (this.tradeRetryAt || 0)) return;
        this.tradeKeyAsked = key;
        fetch(window.location.pathname, { headers: { 'Accept': 'text/html' } })
            .then(resp => (resp.ok ? resp.text() : Promise.reject(new Error('HTTP ' + resp.status))))
            .then(html => {
                const fresh = new DOMParser().parseFromString(html, 'text/html').querySelector('.recent-trades-card');
                if (!fresh) return;
                card.querySelectorAll('.trade-line, .empty-state').forEach(el => el.remove());
                fresh.querySelectorAll('.trade-line, .empty-state').forEach(el => card.appendChild(document.importNode(el, true)));
                card.dataset.lastTrade = fresh.dataset.lastTrade || key;
            })
            .catch(() => {   // try again on a later update
                this.tradeKeyAsked = null;
                this.tradeRetryAt = Date.now() + 30000;
            });
    }

    // The figures of the Portfolio page and of a symbol's page, which are
    // drawn by the server: with updates coming in, the page is asked for
    // again and its [data-live-part] blocks are taken over. They used to
    // stand still under a chart that moved. No more often than this, only
    // while someone looks, and not under a finger.
    refreshLiveParts() {
        const parts = document.querySelectorAll('[data-live-part]');
        if (!parts.length || this.livePartsBusy || document.hidden || this.pressing) return;
        const now = Date.now();
        // the page as it was just drawn needs nothing yet
        this.livePartsAt = this.livePartsAt || now;
        if (now - this.livePartsAt < 15000) return;
        this.livePartsAt = now;
        this.livePartsBusy = true;
        fetch(window.location.pathname, { headers: { 'Accept': 'text/html' } })
            .then(resp => (resp.ok ? resp.text() : Promise.reject(new Error('HTTP ' + resp.status))))
            .then(html => {
                const fresh = new DOMParser().parseFromString(html, 'text/html');
                const drawn = Number(fresh.body.dataset.drawn);
                // The phone's own copy, served while the server is away
                if (!drawn || drawn <= Number(document.body.dataset.drawn) || this.pressing) return;
                let changed = false;
                parts.forEach(part => {
                    const next = fresh.querySelector(`[data-live-part="${part.dataset.livePart}"]`);
                    if (!next || part._html === next.innerHTML) return;
                    part._html = next.innerHTML;
                    part.innerHTML = next.innerHTML;
                    changed = true;
                });
                document.body.dataset.drawn = String(drawn);
                if (changed) document.dispatchEvent(new Event('live-parts'));
            })
            .catch(() => { /* the next update tries again */ })
            .finally(() => { this.livePartsBusy = false; });
    }

    // Trades and a symbol's page list trades as they were when the page was
    // drawn. A newer one (for this symbol, on a symbol page) is announced
    // with a notice that reloads on a tap, rather than by redrawing a list
    // someone may be reading or filtering.
    noticeNewTrade(key) {
        const page = document.querySelector('[data-stale-on-trade]');
        if (!page || !key || key === page.dataset.staleOnTrade || this.tradeNotice) return;
        const only = page.dataset.staleSymbol;
        if (only && key.split('|')[1] !== only) return;
        const notice = document.createElement('button');
        notice.type = 'button';
        notice.className = 'page-toast new-trade-notice show';
        notice.textContent = 'New trade — tap to load it';
        notice.addEventListener('click', () => window.location.reload());
        document.body.appendChild(notice);
        this.tradeNotice = notice;
    }

    updateConnectionStatus(connected) {
        let indicator = document.getElementById('ws-status');
        if (!indicator) {
            indicator = document.createElement('span');
            indicator.id = 'ws-status';
            indicator.className = 'ws-status';
            indicator.setAttribute('role', 'status');
            indicator.setAttribute('aria-live', 'polite');
            const statusBar = document.querySelector('.status-bar');
            const headerRight = document.querySelector('.header-right');
            if (headerRight) {
                headerRight.insertBefore(indicator, headerRight.firstChild);
            } else if (statusBar) {
                statusBar.insertBefore(indicator, statusBar.firstChild);
            }
        }

        if (connected) {
            indicator.textContent = '';
            indicator.className = 'ws-status connected';
            indicator.setAttribute('aria-label', 'Live connection');
            indicator.title = 'LIVE';
        } else {
            indicator.textContent = '';
            indicator.className = 'ws-status disconnected';
            indicator.setAttribute('aria-label', 'Offline connection');
            indicator.title = 'OFFLINE';
        }

        this.showNotLive(!connected);

        const stickyWs = document.getElementById('sticky-ws-value');
        if (stickyWs) {
            stickyWs.textContent = connected ? 'LIVE' : 'OFFLINE';
            stickyWs.className = `sticky-value ${connected ? 'positive' : 'negative'}`;
        }
    }

    // A dropped connection leaves the last figures on the page looking
    // current. After a few seconds without one, say so and say from when
    // they are; a tap tries again now.
    showNotLive(lost) {
        if (!lost) {
            clearTimeout(this.notLiveTimer);
            this.notLiveTimer = null;
            if (this.notLive) this.notLive.remove();
            this.notLive = null;
            return;
        }
        if (this.notLiveTimer || this.notLive) return;
        this.notLiveTimer = setTimeout(() => {
            this.notLiveTimer = null;
            if (this.isConnected) return;
            const from = new Date(this.liveAt || Number(document.body.dataset.drawn) || Date.now());
            const today = from.toDateString() === new Date().toDateString();
            const when = (today ? '' : `${from.getMonth() + 1}/${from.getDate()} `)
                + `${String(from.getHours()).padStart(2, '0')}:${String(from.getMinutes()).padStart(2, '0')}`;
            const bar = document.createElement('button');
            bar.type = 'button';
            bar.className = 'not-live';
            bar.innerHTML = `<span class="not-live-dot" aria-hidden="true"></span><span>Not connected · as of ${when}</span>`;
            bar.setAttribute('aria-label', `Not connected. Figures are from ${when}. Try again`);
            bar.addEventListener('click', () => {
                bar.classList.add('is-trying');
                setTimeout(() => bar.classList.remove('is-trying'), 1500);
                this.reconnectNow();
            });
            document.body.appendChild(bar);
            this.notLive = bar;
        }, 3000);
    }

    startPing() {
        this.pingInterval = setInterval(() => {
            if (this.ws && this.ws.readyState === WebSocket.OPEN) {
                this.ws.send('ping');
            }
        }, 30000);
    }

    stopPing() {
        if (this.pingInterval) {
            clearInterval(this.pingInterval);
            this.pingInterval = null;
        }
    }

    // Keep trying for as long as the page is open. It used to give up after
    // ten attempts (under three minutes), so a longer outage — a deploy, a
    // tunnel on the train — left the page showing old numbers for good.
    scheduleReconnect() {
        if (this.reconnectTimer) return;
        this.reconnectAttempts++;
        const delay = Math.min(
            this.reconnectDelay * this.reconnectAttempts, this.maxReconnectDelay);
        console.log(`Reconnecting in ${delay}ms (attempt ${this.reconnectAttempts})`);

        this.reconnectTimer = setTimeout(() => {
            this.reconnectTimer = null;
            this.connect();
        }, delay);
    }

    // Reconnect now instead of waiting out the current delay
    reconnectNow() {
        if (this.ws && this.ws.readyState <= WebSocket.OPEN) return;
        if (this.reconnectTimer) {
            clearTimeout(this.reconnectTimer);
            this.reconnectTimer = null;
        }
        this.reconnectAttempts = 0;
        this.connect();
    }

    // Utility functions
    formatKRW(value, showSign = false) {
        const num = Math.round(value);
        const formatted = Math.abs(num).toLocaleString('ko-KR');
        if (showSign && num !== 0) {
            return (num >= 0 ? '+' : '-') + formatted + ' KRW';
        }
        return formatted + ' KRW';
    }

    formatUSD(value, showSign = false, decimals = 2, truncate = false) {
        let magnitude = Math.abs(value);
        if (truncate) {
            // Round to extra precision first to absorb binary float noise
            // (743.5599999999999 -> "743.56000"), then cut the string at
            // `decimals` instead of rounding. Mirrors _usd_signed's
            // Decimal-based truncation server-side.
            const fixed = magnitude.toFixed(decimals + 4);
            const dot = fixed.indexOf('.');
            magnitude = parseFloat(fixed.slice(0, dot + 1 + decimals));
        }
        const formatted = usdNumber(magnitude, decimals);
        if (showSign && value !== 0) {
            return (value >= 0 ? '+$' : '-$') + formatted;
        }
        // Cash can be below zero; without the sign it read as money in hand
        return (value < 0 ? '-$' : '$') + formatted;
    }

    formatPrice(price, market) {
        if (price === null || price === undefined) return '-';
        if (market === 'KRX') {
            return Math.round(price).toLocaleString('ko-KR');
        }
        return '$' + usdNumber(price, 2);
    }

    formatPnl(pnl, market) {
        if (pnl === null || pnl === undefined) return '-';
        if (market === 'KRX') {
            const sign = pnl >= 0 ? '+' : '';
            return sign + Math.round(pnl).toLocaleString('ko-KR');
        }
        const sign = pnl > 0 ? '+' : (pnl < 0 ? '-' : '');
        return sign + '$' + Math.abs(pnl).toLocaleString('en-US', {
            minimumFractionDigits: 2,
            maximumFractionDigits: 2
        });
    }

    // Same bands and classes as the server's rsi_class(), from the symbol's
    // own ladder. Fixed numbers here recoloured the table on the first update.
    getRSIClass(rsi, symbol) {
        const value = Number(rsi);
        if (rsi === null || rsi === undefined || Number.isNaN(value)) return '';
        const { buy_1, buy_2, sell_1, sell_2 } = (this.rsiThresholds || {})[symbol] || {};
        if (value <= (buy_1 ?? 30) + 5) return value <= (buy_2 ?? 25) ? 'rsi-low rsi-deep' : 'rsi-low';
        if (value >= (sell_1 ?? 70) - 5) return value >= (sell_2 ?? 75) ? 'rsi-high rsi-deep' : 'rsi-high';
        return 'rsi-neutral';
    }

    escapeHTML(value) {
        return String(value).replace(/[&<>"']/g, char => ({
            '&': '&amp;',
            '<': '&lt;',
            '>': '&gt;',
            '"': '&quot;',
            "'": '&#39;',
        })[char]);
    }
}

// Initialize WebSocket connection
let dashboardWS = null;

// iOS suspends a page in the background and drops its WebSocket; the
// reconnect attempts then burn out while timers are frozen, and the page
// came back showing stale numbers with nothing to refresh it — a Home
// Screen app has no reload button. On return, reconnect, and reload the
// read-only pages if they sat long enough to have gone stale. Pages with
// forms (settings, backtest, symbols) are left alone so nothing typed is
// lost.
const RESUME_RELOAD_AFTER_MS = 5 * 60 * 1000;
const RESUME_RELOAD_PAGES = ['dashboard', 'portfolio', 'trades', 'performance', 'analytics'];
let hiddenSince = null;

function onResume() {
    const hiddenFor = hiddenSince === null ? 0 : Date.now() - hiddenSince;
    hiddenSince = null;
    const page = document.body.className.replace(/^.*\bpage-(\w+).*$/, '$1');
    if (hiddenFor >= RESUME_RELOAD_AFTER_MS && RESUME_RELOAD_PAGES.includes(page)) {
        window.location.reload();
        return;
    }
    if (dashboardWS) dashboardWS.reconnectNow();
}

// The network came back: do not sit out the rest of a 30 s wait
window.addEventListener('online', () => { if (dashboardWS) dashboardWS.reconnectNow(); });

document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') hiddenSince = Date.now();
    else onResume();
});
// Restored from the back/forward cache: no visibilitychange is fired
window.addEventListener('pageshow', (e) => { if (e.persisted) onResume(); });

// "today" is measured from the value at midnight KST, which the server
// writes into the page. A dashboard left open across midnight would keep
// counting from yesterday's value, so it reloads itself just after.
function reloadAtKstMidnight() {
    if (!document.getElementById('day-base')) return;
    const DAY = 24 * 60 * 60 * 1000;
    const kstNow = Date.now() + 9 * 60 * 60 * 1000;
    setTimeout(() => window.location.reload(), DAY - (kstNow % DAY) + 5000);
}

// The timer above runs on this device's clock and does not advance while a
// laptop sleeps: a clock a few seconds fast reloaded before the server's
// midnight and got yesterday's baseline for another day, and a lid closed
// over midnight reloaded late. Every live update carries the day the server
// is measuring, so a page showing another day reloads on the next one.
let dayReloadAsked = false;
function reloadIfDayChanged(serverDay) {
    const el = document.getElementById('day-base');
    const pageDay = el && el.dataset.day;
    if (!serverDay || !pageDay || serverDay === pageDay || dayReloadAsked) return;
    dayReloadAsked = true;
    window.location.reload();
}

// On a phone the dashboard is one long column — about five screens with
// twenty positions. Each section's title folds it away, and the choice is
// remembered on this device. Wider screens show the sections side by side
// and keep them open.
const FOLD_KEY = 'berich.folded';
function initFoldableCards() {
    const cards = document.querySelectorAll('[data-fold]');
    if (!cards.length) return;
    const phone = window.matchMedia('(max-width: 768px)');
    let folded = {};
    try { folded = JSON.parse(localStorage.getItem(FOLD_KEY) || '{}') || {}; } catch (e) { folded = {}; }
    cards.forEach(card => {
        const title = card.querySelector(':scope > .section-title, :scope > h3');
        if (!title || title.querySelector('.fold-toggle')) return;
        // The title's own text (and count), not the controls beside it
        const firstSpan = title.querySelector(':scope > span:first-child');
        const holder = (firstSpan && !firstSpan.classList.contains('count')) ? firstSpan : title;
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'fold-toggle';
        while (holder.firstChild) button.appendChild(holder.firstChild);
        holder.appendChild(button);
        const apply = isFolded => {
            card.classList.toggle('is-folded', isFolded);
            button.setAttribute('aria-expanded', String(!isFolded));
        };
        apply(!!folded[card.dataset.fold]);
        button.addEventListener('click', () => {
            if (!phone.matches) return;
            const next = !card.classList.contains('is-folded');
            apply(next);
            if (next) folded[card.dataset.fold] = 1; else delete folded[card.dataset.fold];
            try { localStorage.setItem(FOLD_KEY, JSON.stringify(folded)); } catch (e) { /* private mode */ }
        });
    });
    // the page's own first-paint rule (index.html) has done its job
    const prefold = document.getElementById('prefold');
    if (prefold) prefold.remove();
}

// Results that appear under a form (a backtest run) can land below the
// fold: bring them up when most of the block is out of sight.
function revealBelow(el) {
    if (!el) return;
    const top = el.getBoundingClientRect().top;
    if (top < window.innerHeight * 0.6) return;
    const calm = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    window.scrollTo({ top: window.scrollY + top - 12, behavior: calm ? 'auto' : 'smooth' });
}

// An error under a form can appear off screen (or behind a bar pinned to
// the bottom): bring it to the middle of the view when it is not visible.
function revealMessage(el) {
    if (!el) return;
    const r = el.getBoundingClientRect();
    if (r.top >= 0 && r.bottom <= window.innerHeight - 150) return;
    const calm = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    el.scrollIntoView({ block: 'center', behavior: calm ? 'auto' : 'smooth' });
}

// ===================== Pull to refresh =====================
// A Home Screen app on iOS has no reload button and no pull-to-refresh of
// its own. iOS lets the page be dragged past its top (scrollY goes
// negative while the finger is down), so that drag is the gesture: nothing
// is intercepted and ordinary scrolling is untouched. Browsers bring their
// own pull-to-refresh, so this runs only in the installed app.
const PULL_REFRESH_AT = 78;          // px past the top before letting go reloads
const PULL_SKIP_PAGES = ['settings', 'backtest'];   // forms and results would be lost

function initPullToRefresh() {
    if (window.navigator.standalone !== true) return;
    const page = document.body.className.replace(/^.*\bpage-(\w+).*$/, '$1');
    if (PULL_SKIP_PAGES.includes(page)) return;

    const mark = document.createElement('div');
    mark.className = 'pull-refresh';
    mark.setAttribute('aria-hidden', 'true');
    mark.innerHTML = '<span class="pull-refresh-ring"></span>';
    document.body.appendChild(mark);

    let tracking = false;
    let pulled = 0;
    let reloading = false;

    const busy = () => {
        if (document.querySelector('.sheet-backdrop.show, .add-symbol-card.open, .sym-row.editing')) return true;
        // Typing only. A select keeps the focus after its picker has closed,
        // and would switch the gesture off for as long as it did.
        const el = document.activeElement;
        if (!el) return false;
        if (el.tagName === 'TEXTAREA') return true;
        return el.tagName === 'INPUT' && !/^(checkbox|radio|range|button|submit)$/.test(el.type);
    };
    const draw = () => {
        const ratio = Math.min(pulled / PULL_REFRESH_AT, 1);
        mark.style.setProperty('--pull', ratio.toFixed(3));
        mark.classList.toggle('is-visible', pulled > 6);
        mark.classList.toggle('is-armed', ratio >= 1);
    };
    const follow = () => {
        if (!tracking || reloading) return;
        pulled = Math.max(0, -window.scrollY);
        draw();
    };

    document.addEventListener('touchstart', (e) => {
        if (reloading) return;
        tracking = e.touches.length === 1 && window.scrollY <= 0 && !busy();
        pulled = 0;
    }, { passive: true });
    document.addEventListener('touchmove', follow, { passive: true });
    window.addEventListener('scroll', follow, { passive: true });
    const release = () => {
        if (!tracking || reloading) return;
        tracking = false;
        if (pulled >= PULL_REFRESH_AT) {
            reloading = true;
            mark.classList.add('is-loading');
            window.location.reload();
            return;
        }
        pulled = 0;
        draw();
    };
    document.addEventListener('touchend', release, { passive: true });
    document.addEventListener('touchcancel', () => { tracking = false; pulled = 0; draw(); }, { passive: true });
}

// The market line on the dashboard. The page gets the coming sessions with
// their start times and steps through them itself: while the market is
// closed the server sends nothing.
function initMarketLine() {
    const lines = document.querySelectorAll('[data-market]');
    if (!lines.length) return;
    let sessions = [];
    try { sessions = JSON.parse(lines[0].dataset.sessions); } catch (e) { return; }
    const show = () => {
        const now = Date.now();
        const current = sessions.filter(s => s.from <= now).pop() || sessions[0];
        if (!current) return;
        lines.forEach(line => {
            line.className = `market-line ${current.session}`;
            line.querySelector('b').textContent = current.label;
            line.querySelector('span').textContent = current.note;
        });
        // No update comes any more to take a fault back (see _system_status)
        const alert = document.getElementById('sys-alert');
        if (alert && current.session === 'closed') alert.hidden = true;
    };
    show();
    setInterval(show, 20000);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) show(); });
}

document.addEventListener('DOMContentLoaded', () => {
    initFoldableCards();
    initMarketLine();
    const showAll = document.getElementById('activity-all');
    if (showAll) showAll.addEventListener('click', () => {
        const open = document.getElementById('activity-list').classList.toggle('is-open');
        showAll.textContent = open ? 'Show less' : 'Show all';
        showAll.setAttribute('aria-expanded', String(open));
    });
    initPullToRefresh();
    dashboardWS = new DashboardWebSocket();
    ['pointerdown', 'touchstart'].forEach(e => document.addEventListener(e, () => { dashboardWS.pressing = true; }, { passive: true }));
    ['pointerup', 'pointercancel', 'touchend', 'touchcancel'].forEach(e => document.addEventListener(e, () => {
        setTimeout(() => { dashboardWS.pressing = false; }, 400);   // the click comes after
    }, { passive: true }));
    dashboardWS.connect();
    reloadAtKstMidnight();
    initPositionRowLinks();
    initSwipeNav();
    initChartTheme();
    initRSISort();
    initPositionsSort();
    initTooltips();
});

// Custom tooltip for [data-tip] elements — hover on desktop, tap on mobile.
// Shared by every page; .tip-box lives in style.css.
function initTooltips() {
    const box = document.createElement('div');
    box.className = 'tip-box';
    document.body.appendChild(box);
    let openEl = null;
    let shownAt = 0;

    function show(el) {
        const text = el.dataset.tip;
        box.textContent = text;
        // Multi-line tips (a formula, say) need the line breaks kept; the
        // default nowrap would run them into one line.
        box.style.whiteSpace = text.includes('\n') ? 'pre-line' : '';
        const r = el.getBoundingClientRect();
        box.style.left = Math.round(r.left + r.width / 2) + 'px';
        box.style.top = Math.round(r.top) + 'px';
        box.style.transform = 'translate(-50%, calc(-100% - 8px))';
        box.classList.add('visible');
        openEl = el;
        shownAt = Date.now();
    }
    function hide() {
        box.classList.remove('visible');
        openEl = null;
    }

    document.querySelectorAll('[data-tip]').forEach(el => {
        el.addEventListener('mouseenter', () => show(el));
        el.addEventListener('mouseleave', hide);
        el.addEventListener('focus', () => show(el));
        el.addEventListener('blur', hide);
        el.addEventListener('click', (e) => {
            e.stopPropagation();
            // A tap focuses the element (showing the tip) and then clicks it;
            // that click must not close the tip it just opened
            if (openEl === el && Date.now() - shownAt > 400) hide();
            else show(el);
        });
    });
    document.addEventListener('click', hide);
}

// A remembered choice is a convenience: storage that is blocked or full
// must not stop the page from starting.
function storeGet(key) {
    try { return localStorage.getItem(key); } catch (e) { return null; }
}
function storeSet(key, value) {
    try { localStorage.setItem(key, value); } catch (e) { /* private mode */ }
}

function initSortControls(selectId, dirId, storageKey, apply) {
    const select = document.getElementById(selectId);
    const dirBtn = document.getElementById(dirId);
    if (!select || !dirBtn) return;

    const savedKey = storeGet(storageKey + 'Key');
    const savedDir = storeGet(storageKey + 'Dir');
    // a remembered key the list no longer offers would leave the box blank
    if (savedKey && [...select.options].some(o => o.value === savedKey)) select.value = savedKey;
    if (savedDir === 'asc' || savedDir === 'desc') dirBtn.dataset.dir = savedDir;
    dirBtn.textContent = dirBtn.dataset.dir === 'desc' ? '↓' : '↑';

    const run = () => { if (dashboardWS) apply(); };

    select.addEventListener('change', () => {
        storeSet(storageKey + 'Key', select.value);
        run();
    });
    dirBtn.addEventListener('click', () => {
        const next = dirBtn.dataset.dir === 'desc' ? 'asc' : 'desc';
        dirBtn.dataset.dir = next;
        dirBtn.textContent = next === 'desc' ? '↓' : '↑';
        storeSet(storageKey + 'Dir', next);
        run();
    });
    run();
}

function initRSISort() {
    initSortControls('rsi-sort', 'rsi-sort-dir', 'rsiSort', () => dashboardWS.sortRSIGrid());
}

function initPositionsSort() {
    initSortControls('positions-sort', 'positions-sort-dir', 'positionsSort', () => dashboardWS.sortPositions());
}

function initPositionRowLinks() {
    document.addEventListener('click', event => {
        const row = event.target.closest('.position-row[data-href]');
        if (!row || event.target.closest('a, button, input, select, textarea')) return;
        window.location.href = row.dataset.href;
    });

    document.addEventListener('keydown', event => {
        if (event.key !== 'Enter' && event.key !== ' ') return;
        const row = event.target.closest('.position-row[data-href]');
        if (!row || event.target.closest('a, button, input, select, textarea')) return;
        event.preventDefault();
        window.location.href = row.dataset.href;
    });
}

// ===================== Swipe Navigation =====================
function initSwipeNav() {
    // Disabled: swipe navigation removed (caused accidental page changes)
}

// ===================== Chart Theme Detection =====================
function initChartTheme() {
    // Pages push each lightweight-chart they create onto window.__charts
    // (their scripts run before this file). Charts are built with the dark
    // palette, so repaint them for the light theme and on theme changes.
    const mq = window.matchMedia ? window.matchMedia('(prefers-color-scheme: light)') : null;
    const charts = window.__charts = window.__charts || [];

    function apply(chart) {
        const isLight = mq ? mq.matches : false;
        const line = isLight ? '#e2e8f0' : '#1e293b';
        try {
            chart.applyOptions({
                layout: {
                    background: { color: isLight ? '#f8fafc' : '#0f172a' },
                    textColor: isLight ? '#64748b' : '#94a3b8',
                },
                grid: { vertLines: { color: line }, horzLines: { color: line } },
                rightPriceScale: { borderColor: line },
                timeScale: { borderColor: line },
            });
        } catch (e) { /* chart already removed */ }
    }

    charts.forEach(apply);
    charts.push = function (chart) {
        Array.prototype.push.call(this, chart);
        apply(chart);
        return this.length;
    };
    if (mq) mq.addEventListener('change', () => charts.forEach(apply));
}
