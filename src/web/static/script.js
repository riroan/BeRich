// BeRich Dashboard Scripts - WebSocket Real-time Updates

class DashboardWebSocket {
    constructor() {
        this.ws = null;
        this.reconnectAttempts = 0;
        this.maxReconnectAttempts = 10;
        this.reconnectDelay = 3000;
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
            console.log('Received:', message.type);

            if (message.type === 'init' || message.type === 'tick' || message.type === 'update') {
                this.updateDashboard(message.data);
            }
        } catch (error) {
            console.error('Error handling message:', error);
        }
    }

    updateDashboard(data) {
        if (!data) return;
        if (data.symbol_names) this.symbolNames = data.symbol_names;

        // Update balance cards
        this.updateBalances(data);

        // Update positions table
        if (data.positions) {
            this.updatePositionsTable(data.positions);
        }

        if (data.decisions) this.updateActivity(data.decisions);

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
            krwPnl.className = `value small ${data.pnl_krw >= 0 ? 'positive' : 'negative'}`;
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
            usdPnl.className = `value small ${data.pnl_usd >= 0 ? 'positive' : 'negative'}`;
        }

        const usdPnlPct = document.getElementById('pnl-usd-pct');
        if (usdPnlPct && data.pnl_usd !== undefined && data.balance_usd) {
            const pct = data.pnl_usd / data.balance_usd * 100;
            usdPnlPct.textContent = `${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%`;
            usdPnlPct.className = data.pnl_usd >= 0 ? 'positive' : 'negative';
        }

        const stickyUsdPnl = document.getElementById('sticky-pnl-usd');
        if (stickyUsdPnl && data.pnl_usd !== undefined) {
            stickyUsdPnl.textContent = this.formatUSD(data.pnl_usd, true, 2, true);
            stickyUsdPnl.className = `sticky-value ${data.pnl_usd >= 0 ? 'positive' : 'negative'}`;
        }

        // Mobile hero summary (mirrors the desktop cards above)
        const heroBalance = document.getElementById('hero-balance');
        if (heroBalance && data.balance_usd !== undefined) {
            heroBalance.textContent = this.formatUSD(data.balance_usd);
        }

        const heroPnl = document.getElementById('hero-pnl');
        if (heroPnl && data.pnl_usd !== undefined) {
            heroPnl.textContent = this.formatUSD(data.pnl_usd, true, 2, true);
            const sign = data.pnl_usd >= 0 ? 'positive' : 'negative';
            heroPnl.className = `hero-stat-value ${sign}`;
            const heroPnlPct = document.getElementById('hero-pnl-pct');
            if (heroPnlPct && data.balance_usd) {
                const pct = data.pnl_usd / data.balance_usd * 100;
                heroPnlPct.textContent = `${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%`;
                heroPnlPct.className = sign;
            }
        }

        // Today's change: live balance against the day-start value the
        // server rendered (07:00 KST rollover, deposits excluded)
        const base = parseFloat((document.getElementById('day-base') || {dataset: {}}).dataset.dayBase);
        if (Number.isFinite(base) && base > 0 && data.balance_usd !== undefined) {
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

        if (positions.length === 0) {
            tbody.innerHTML = '<tr><td colspan="6" class="empty">No positions</td></tr>';
            return;
        }

        tbody.innerHTML = positions.map(pos => {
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
                    tabindex="0" role="link" aria-label="Open ${escapedSymbol} chart">
                    <td data-label="Symbol" class="full-width"><a href="${href}" class="sym-badge">${escapedSymbol}</a>${this.nameTag(pos.symbol) || `<span class="sym-name pos-market">${this.escapeHTML(pos.market || '')}</span>`}</td>
                    <td data-label="Price">${this.formatPrice(pos.current_price, pos.market)}</td>
                    <td data-label="Value"><span class="pos-main">${krx ? Math.round(value).toLocaleString('en-US') : this.formatUSD(value, false, 0)}</span><span class="pos-sub">${qty.toLocaleString('en-US')} sh</span></td>
                    <td data-label="P&L" class="${pos.pnl_pct >= 0 ? 'positive' : 'negative'}"><span class="pos-main">${pos.pnl_pct >= 0 ? '+' : ''}${pos.pnl_pct.toFixed(1)}%</span><span class="pos-sub">${krx ? (pnl >= 0 ? '+' : '') + Math.round(pnl).toLocaleString('en-US') : this.formatUSD(pnl, true)}</span></td>
                    <td data-label="RSI" class="${this.getRSIClass(pos.rsi)}">
                        ${pos.rsi != null ? Number(pos.rsi).toFixed(1) : '-'}
                    </td>
                    <td data-label="Stage">${this.renderStageCell(pos)}</td>
                </tr>
            `;
        }).join('');

        this.sortPositions();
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

    updateActivity(items) {
        const list = document.getElementById('activity-list');
        if (!list) return;
        const tags = {order: 'ORDER', blocked: 'HOLD', rejected: 'REJECTED'};
        if (!items.length) {
            list.innerHTML = '<li class="empty-state">No activity yet</li>';
            return;
        }
        const link = sym => `<a href="/symbol/${encodeURIComponent(sym)}">${this.escapeHTML(sym)}</a>`;
        list.innerHTML = items.map(d => {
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
        }).join('');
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
        if (symbols.length === 0) {
            grid.innerHTML = '<p class="empty">No RSI data</p>';
            return;
        }

        // Positions table is refreshed just before this, so its rows are the
        // current holdings.
        const held = new Set(
            Array.from(document.querySelectorAll('#positions-table .position-row'))
                .map(row => row.dataset.symbol)
        );

        grid.innerHTML = symbols.map(symbol => {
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
                   data-symbol="${escapedSymbol}" data-rsi="${rsi}" data-price="${price != null ? price : ''}"
                   aria-label="Open ${escapedSymbol} chart">
                    <div class="rsi-left">
                        <div class="rsi-symbol">${escapedSymbol}</div>
                        ${this.nameTag(symbol, 'div')}
                        <div class="rsi-price">${price ? this.formatPrice(price, market) : ''}</div>
                    </div>
                    <span class="rsi-value ${this.getRSIClass(rsi)}">${rsi != null ? Number(rsi).toFixed(1) : '-'}</span>
                </a>
            `;
        }).join('');

        this.sortRSIGrid();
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
        // [chip id, healthy?, text when healthy, text when not]
        [
            ['sys-auto', status.auto_trading_enabled, 'ON', 'OFF'],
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
        const lastPrice = document.getElementById('last-price-update');
        if (lastPrice) lastPrice.textContent = status.last_price_update || '-';
        const lastRun = document.getElementById('last-strategy-run');
        if (lastRun) lastRun.textContent = status.last_strategy_run || '-';
    }

    updateLastUpdateTime(lastUpdate) {
        const date = new Date(lastUpdate);
        const formattedTime = Number.isNaN(date.getTime())
            ? (lastUpdate || 'N/A')
            : date.toLocaleTimeString('ko-KR', {
                hour: '2-digit',
                minute: '2-digit',
                second: '2-digit',
                hour12: false,
            });
        // Header timestamp was removed; keep the desktop sticky-pnl "Last" in sync.
        const updateTime = document.getElementById('last-update-time') || document.querySelector('.update-time');
        if (updateTime) updateTime.textContent = `Last: ${formattedTime}`;
        const stickyLast = document.getElementById('sticky-last-update');
        if (stickyLast) stickyLast.textContent = formattedTime;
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

        const stickyWs = document.getElementById('sticky-ws-value');
        if (stickyWs) {
            stickyWs.textContent = connected ? 'LIVE' : 'OFFLINE';
            stickyWs.className = `sticky-value ${connected ? 'positive' : 'negative'}`;
        }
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

    scheduleReconnect() {
        if (this.reconnectAttempts >= this.maxReconnectAttempts) {
            console.log('Max reconnect attempts reached');
            return;
        }

        this.reconnectAttempts++;
        const delay = this.reconnectDelay * this.reconnectAttempts;
        console.log(`Reconnecting in ${delay}ms (attempt ${this.reconnectAttempts})`);

        setTimeout(() => {
            this.connect();
        }, delay);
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
        const formatted = magnitude.toLocaleString('en-US', {
            minimumFractionDigits: decimals,
            maximumFractionDigits: decimals
        });
        if (showSign && value !== 0) {
            return (value >= 0 ? '+$' : '-$') + formatted;
        }
        return '$' + formatted;
    }

    formatPrice(price, market) {
        if (price === null || price === undefined) return '-';
        if (market === 'KRX') {
            return Math.round(price).toLocaleString('ko-KR');
        }
        return '$' + price.toLocaleString('en-US', {
            minimumFractionDigits: 2,
            maximumFractionDigits: 2
        });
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

    getRSIClass(rsi) {
        const value = Number(rsi);
        if (rsi === null || rsi === undefined || Number.isNaN(value)) return 'rsi-neutral';
        if (value <= 24 || value >= 76) return 'rsi-danger';
        if (value <= 35 || value >= 65) return 'rsi-warning';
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
    if (dashboardWS && (!dashboardWS.ws || dashboardWS.ws.readyState > WebSocket.OPEN)) {
        dashboardWS.reconnectAttempts = 0;
        dashboardWS.connect();
    }
}

document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') hiddenSince = Date.now();
    else onResume();
});
// Restored from the back/forward cache: no visibilitychange is fired
window.addEventListener('pageshow', (e) => { if (e.persisted) onResume(); });

document.addEventListener('DOMContentLoaded', () => {
    dashboardWS = new DashboardWebSocket();
    dashboardWS.connect();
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

function initSortControls(selectId, dirId, storageKey, apply) {
    const select = document.getElementById(selectId);
    const dirBtn = document.getElementById(dirId);
    if (!select || !dirBtn) return;

    const savedKey = localStorage.getItem(storageKey + 'Key');
    const savedDir = localStorage.getItem(storageKey + 'Dir');
    if (savedKey) select.value = savedKey;
    if (savedDir === 'asc' || savedDir === 'desc') dirBtn.dataset.dir = savedDir;
    dirBtn.textContent = dirBtn.dataset.dir === 'desc' ? '↓' : '↑';

    const run = () => { if (dashboardWS) apply(); };

    select.addEventListener('change', () => {
        localStorage.setItem(storageKey + 'Key', select.value);
        run();
    });
    dirBtn.addEventListener('click', () => {
        const next = dirBtn.dataset.dir === 'desc' ? 'asc' : 'desc';
        dirBtn.dataset.dir = next;
        dirBtn.textContent = next === 'desc' ? '↓' : '↑';
        localStorage.setItem(storageKey + 'Dir', next);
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
