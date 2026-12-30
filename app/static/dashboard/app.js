// Global State
let prevStrategies = {};
let isBotRunning = false;
let selectedDate = '';
let lastDashboardData = null;

// DOM elements
const statusIndicator = document.getElementById('status-indicator');
const statusText = document.getElementById('status-text');
const dailyPnlEl = document.getElementById('daily-pnl');
const dailyPnlSubtext = document.getElementById('daily-pnl-subtext');
const accumulatedPnlEl = document.getElementById('accumulated-pnl');
const strategyModeEl = document.getElementById('strategy-mode');
const tradeAllowedEl = document.getElementById('trade-allowed-status');
const symbolsGrid = document.getElementById('symbols-grid');
const tradesTbody = document.getElementById('trades-tbody');
const toastContainer = document.getElementById('toast-container');

// Advanced Performance Widget Elements
const widgetTotalProfit = document.getElementById('widget-total-profit');
const widgetWinRate = document.getElementById('widget-win-rate');
const widgetTotalTrades = document.getElementById('widget-total-trades');
const widgetRatio = document.getElementById('widget-ratio');
const widgetDrawdown = document.getElementById('widget-drawdown');
const widgetTotalFees = document.getElementById('widget-total-fees');
const widgetTotalFeesBreakdown = document.getElementById('widget-total-fees-breakdown');

// Filter & Control Elements
const filterDateInput = document.getElementById('filter-date');
const btnClearFilter = document.getElementById('btn-clear-filter');
const btnToggleBot = document.getElementById('btn-toggle-bot');
const btnResetOps = document.getElementById('btn-reset-ops');
const btnLogout = document.getElementById('btn-logout');

// Fetch dashboard metrics from FastAPI API
async function fetchMetrics() {
    try {
        const response = await fetch('/api/v1/dashboard');
        if (response.status === 401) {
            // Redirect to login if unauthorized
            window.location.href = 'login.html';
            return;
        }
        if (!response.ok) {
            throw new Error(`HTTP error! status: ${response.status}`);
        }
        const data = await response.json();
        updateUI(data);

        // If a date filter is selected, load filtered trades, otherwise render recent trades from response
        if (selectedDate) {
            fetchFilteredTrades();
        } else {
            renderTrades(data.recent_trades || []);
        }
    } catch (error) {
        console.error('Error fetching dashboard data:', error);
        setOfflineUI();
    }
}

// Fetch trades filtered by the selected date
async function fetchFilteredTrades() {
    try {
        const url = `/api/v1/dashboard/trades?date=${selectedDate}`;
        const response = await fetch(url);
        if (response.status === 401) {
            window.location.href = 'login.html';
            return;
        }
        if (!response.ok) {
            throw new Error(`HTTP error! status: ${response.status}`);
        }
        const trades = await response.json();
        renderTrades(trades);
    } catch (error) {
        console.error('Error fetching filtered trades:', error);
        tradesTbody.innerHTML = '<tr><td colspan="7" class="loading-placeholder" style="color: var(--accent-red);">Error al cargar transacciones del día.</td></tr>';
    }
}

// Update DOM elements with API response
function updateUI(data) {
    lastDashboardData = data;

    // 0. Update Profile Badge & Brand Title
    const profileBadgeEl = document.getElementById('profile-badge');
    const brandTitleEl = document.getElementById('brand-title');
    if (profileBadgeEl && data.bot_profile) {
        profileBadgeEl.textContent = data.bot_profile;
        if (data.scanner_enabled) {
            profileBadgeEl.style.background = 'rgba(239, 68, 68, 0.2)';
            profileBadgeEl.style.color = '#f87171';
            profileBadgeEl.style.borderColor = 'rgba(239, 68, 68, 0.4)';
        } else {
            profileBadgeEl.style.background = 'rgba(59, 130, 246, 0.2)';
            profileBadgeEl.style.color = '#60a5fa';
            profileBadgeEl.style.borderColor = 'rgba(59, 130, 246, 0.4)';
        }
    }
    if (brandTitleEl && data.project_name) {
        brandTitleEl.textContent = data.project_name;
    }

    // Update Navigation Tab Pills
    const navPortPill = document.getElementById('nav-portfolio-pill');
    if (navPortPill && data.wallet) {
        navPortPill.textContent = `$${(data.wallet.total_usd || 0).toFixed(2)}`;
    }
    const navTradesPill = document.getElementById('nav-trades-pill');
    if (navTradesPill && data.recent_trades) {
        navTradesPill.textContent = `${data.recent_trades.length}`;
    }

    // Update System Tab Information (Consistent Per-Bot View: Core + Satellite)
    const dist = data.capital_distribution || null;
    const sysProfilePill = document.getElementById('system-profile-pill');
    if (sysProfilePill) {
        if (dist) {
            sysProfilePill.textContent = `CORE ${Math.round(dist.classic.pct_of_allocated || 0)}% • SATELLITE ${Math.round(dist.scalper.pct_of_allocated || 0)}%`;
        } else if (data.bot_profile) {
            sysProfilePill.textContent = data.bot_profile;
        }
    }
    const sysProfileDesc = document.getElementById('system-profile-desc');
    if (sysProfileDesc) {
        if (dist) {
            sysProfileDesc.textContent = `Arquitectura dual activa: Clásico (${(dist.classic.symbols || []).join(', ')}) + Scalper (${(dist.scalper.symbols || []).join(', ')} + rotación).`;
        } else {
            sysProfileDesc.textContent = 'Arquitectura Core + Satellite operando en paralelo.';
        }
    }
    const sysCapVal = document.getElementById('system-capital-val');
    if (sysCapVal) {
        if (dist) {
            sysCapVal.innerHTML = `<span style="color:#60a5fa;">🔵 $${parseFloat(dist.classic.allocated_usd || 0).toFixed(0)}</span> + <span style="color:#c084fc;">🟣 $${parseFloat(dist.scalper.allocated_usd || 0).toFixed(0)}</span> = <strong style="color:#ffffff;">$${parseFloat(dist.total_allocated_usd || 0).toFixed(0)} USD</strong>`;
        } else {
            sysCapVal.textContent = '$150.00 USD';
        }
    }
    renderCapitalDistribution(dist);
    const sysScanDesc = document.getElementById('system-scanner-desc');
    if (sysScanDesc && dist && dist.scalper) {
        const s = dist.scalper;
        sysScanDesc.textContent = `Rotación automática Top ${s.scanner_top_n || 2} altcoins USDC (${s.scanner_window || '24h'} window, volumen > $10M) exclusiva del bot Scalper.`;
    }
    const sysScanStatus = document.getElementById('system-scanner-status');
    if (sysScanStatus) {
        const classicState = data.scanner_enabled ? '🟢 ACTIVO' : '⚪ Fijo (Majors)';
        const scalperOn = dist && dist.scalper ? !!dist.scalper.scanner_enabled : false;
        const scalperInt = dist && dist.scalper ? (dist.scalper.scanner_interval_hours || 2) : 2;
        const scalperState = scalperOn ? `🟢 ACTIVO (cada ${scalperInt}h)` : '⚪ Inactivo';
        sysScanStatus.innerHTML = `<div style="display:flex;flex-direction:column;gap:0.2rem;font-size:0.86rem;"><span><strong style="color:#60a5fa;">🔵 Clásico:</strong> <span style="color:var(--text-secondary);">${classicState}</span></span><span><strong style="color:#c084fc;">🟣 Scalper:</strong> <span style="color:${scalperOn ? 'var(--accent-green)' : 'var(--text-secondary)'};">${scalperState}</span></span></div>`;
    }
    const sysFeeVal = document.getElementById('system-fee-val');
    if (sysFeeVal && data.scanner_info) {
        const cFee = `${data.scanner_info.fee_pct}%${data.scanner_info.use_bnb ? ' BNB' : ''}`;
        const sFee = dist && dist.scalper ? `${dist.scalper.fee_pct ?? 0.1}%` : '0.1%';
        const sMin = dist && dist.scalper ? `$${parseFloat(dist.scalper.min_profit_usd || 0.05).toFixed(2)}` : '$0.05';
        sysFeeVal.innerHTML = `<div style="display:flex;flex-direction:column;gap:0.2rem;font-size:0.86rem;"><span><strong style="color:#60a5fa;">🔵 Clásico:</strong> <span style="color:#93c5fd;">${cFee} (BE ${data.scanner_info.round_trip_factor}x)</span></span><span><strong style="color:#c084fc;">🟣 Scalper:</strong> <span style="color:#34d399;">${sFee} • Piso neto +${sMin}</span></span></div>`;
    }

    // 1. System Status & Bot Button Toggle
    isBotRunning = data.bot_running;
    if (isBotRunning) {
        statusIndicator.className = 'status-indicator online';
        statusText.textContent = 'En ejecución (ON)';

        btnToggleBot.textContent = 'Detener Bot';
        btnToggleBot.className = 'btn btn-danger';
    } else {
        statusIndicator.className = 'status-indicator';
        statusText.textContent = 'Inactivo (OFF)';

        btnToggleBot.textContent = 'Iniciar Bot';
        btnToggleBot.className = 'btn btn-primary';
    }

    // Sync System tab bot button
    const btnToggleBotSys = document.getElementById('btn-toggle-bot-system');
    if (btnToggleBotSys) {
        btnToggleBotSys.textContent = isBotRunning ? 'Detener Bot' : 'Iniciar Bot';
        btnToggleBotSys.className = isBotRunning ? 'btn btn-danger' : 'btn btn-primary';
    }

    // 2. Metrics Cards
    // Daily PnL
    const dailyVal = data.daily_pnl || 0.0;
    dailyPnlEl.textContent = `${dailyVal >= 0 ? '+' : ''}${dailyVal.toFixed(4)}`;
    dailyPnlEl.className = `metric-value ${dailyVal >= 0 ? 'positive' : 'negative'}`;

    // Total PnL (Metrics Card)
    const accumVal = data.accumulated_pnl || 0.0;
    accumulatedPnlEl.textContent = `${accumVal >= 0 ? '+' : ''}${accumVal.toFixed(4)}`;
    accumulatedPnlEl.className = `metric-value ${accumVal >= 0 ? 'positive' : 'negative'}`;

    // Strategy Mode & Allowed status
    strategyModeEl.textContent = data.strategy_mode || 'Auto';
    if (data.allowed_to_trade) {
        tradeAllowedEl.textContent = 'Operaciones permitidas';
        tradeAllowedEl.style.color = 'var(--accent-green)';
    } else {
        tradeAllowedEl.textContent = 'Operaciones bloqueadas (Max Drawdown)';
        tradeAllowedEl.style.color = 'var(--accent-red)';
    }

    // 3. Render Advanced Performance Widget
    const perf = data.performance_stats || {};
    const totalProfit = perf.total_profit || 0.0;
    widgetTotalProfit.textContent = `${totalProfit >= 0 ? '+' : ''}$${totalProfit.toFixed(4)}`;
    widgetTotalProfit.className = `stat-value ${totalProfit >= 0 ? 'positive' : 'negative'}`;

    widgetWinRate.textContent = `${(perf.win_rate || 0.0).toFixed(1)}%`;
    widgetTotalTrades.textContent = perf.total_trades || 0;
    if (data.bot_comparison && data.bot_comparison.classic && data.bot_comparison.scalper) {
        const c = data.bot_comparison.classic;
        const s = data.bot_comparison.scalper;
        const cW = parseInt(c.wins || 0, 10), cL = parseInt(c.losses || 0, 10);
        const sW = parseInt(s.wins || 0, 10), sL = parseInt(s.losses || 0, 10);
        widgetRatio.innerHTML = `
            <div><span style="color: var(--accent-green);">${cW + sW}</span> / <span style="color: var(--accent-red);">${cL + sL}</span></div>
            <div style="font-size: 0.72rem; font-weight: 600; color: var(--text-secondary); margin-top: 2px;">
                <span style="color: #60a5fa;">🔵 ${cW}G/${cL}P</span> • <span style="color: #c084fc;">🟣 ${sW}G/${sL}P</span>
            </div>
        `;
    } else {
        widgetRatio.textContent = `${perf.winning_trades || 0} / ${perf.losing_trades || 0}`;
    }

    const dd = perf.max_drawdown || 0.0;
    widgetDrawdown.textContent = `$${dd.toFixed(4)}`;
    widgetDrawdown.className = `stat-value ${dd > 0 ? 'negative' : ''}`;

    if (widgetTotalFees) {
        const comp = data.bot_comparison || {};
        const cFees = parseFloat(comp.classic?.fees || 0.0);
        const sFees = parseFloat(comp.scalper?.fees || 0.0);
        const totalFees = parseFloat(data.total_fees_usd ?? (cFees + sFees));
        widgetTotalFees.textContent = `$${totalFees.toFixed(4)}`;
        if (widgetTotalFeesBreakdown) {
            widgetTotalFeesBreakdown.innerHTML = `<span style="color: #60a5fa;">🔵 $${cFees.toFixed(2)}</span> • <span style="color: #c084fc;">🟣 $${sFees.toFixed(2)}</span>`;
        }
    }

    // Update Topbar Quick KPI Glance
    const topCapital = document.getElementById('topbar-capital');
    const topDaily = document.getElementById('topbar-daily-pnl');
    const topWin = document.getElementById('topbar-win-rate');
    if (topCapital && data.wallet) {
        topCapital.textContent = `$${(data.wallet.total_usd || 0.0).toFixed(2)}`;
    }
    if (topDaily) {
        const dPnl = data.daily_pnl || 0.0;
        topDaily.textContent = `${dPnl >= 0 ? '+' : ''}$${dPnl.toFixed(2)}`;
        topDaily.className = `kpi-val ${dPnl >= 0 ? 'positive' : 'negative'}`;
    }
    if (topWin && data.performance_stats) {
        topWin.textContent = `${(data.performance_stats.win_rate || 0.0).toFixed(1)}%`;
    }

    // 3.5 Render Active Open Positions
    renderActivePositions(data.active_positions || {}, data);

    // 4. Render Symbols Grid & Track Strategy changes
    symbolsGrid.innerHTML = '';
    const symbols = Object.keys(data.symbol_regimes || {});

    if (symbols.length === 0) {
        symbolsGrid.innerHTML = '<div class="loading-placeholder">Sin pares configurados en .env</div>';
    } else {
        symbols.forEach(symbol => {
            const regime = (data.symbol_regimes[symbol] || 'Unknown').toLowerCase();
            const strategyName = data.symbol_strategies[symbol] || 'RSIStrategy';

            // Check if strategy changed for this symbol to trigger a toast
            if (prevStrategies[symbol] && prevStrategies[symbol] !== strategyName) {
                showToast(
                    `Estrategia Actualizada: ${symbol}`,
                    `Cambió de ${prevStrategies[symbol]} a ${strategyName} debido al régimen de mercado.`
                );
            }
            // Save to state
            prevStrategies[symbol] = strategyName;

            const card = document.createElement('div');
            card.className = 'symbol-card clickable-card';
            card.title = `Clic para ver análisis y detalles de ${symbol}`;
            card.onclick = () => openSymbolModal(symbol);
            card.innerHTML = `
                <div class="symbol-header">
                    <span class="symbol-name">${symbol}</span>
                    <span class="regime-tag ${regime}">${data.symbol_regimes[symbol]}</span>
                </div>
                <div class="strategy-info">
                    <span class="strategy-label">Estrategia Activa</span>
                    <span class="strategy-value">${strategyName}</span>
                </div>
                <div style="font-size: 0.75rem; color: #60a5fa; margin-top: 0.5rem; text-align: right; font-weight: 600;">
                    Ver detalle completo ➔
                </div>
            `;
            symbolsGrid.appendChild(card);
        });
    }

    // 5. Render Wallet & Crypto Holdings
    renderWalletPortfolio(data.wallet || {});

    // 6. Render Local AI & Microstructure Analytics
    renderMLInsights(data.ml_insights || {});

    // 7. Render Bot Comparison (Classic vs Scalper), Closed Buy-Sell Cycles, Market Recent Operations & Chart Symbol Selector
    renderBotComparison(data.bot_comparison || null);
    renderClosedCycles(data.closed_cycles || []);
    renderMarketRecentOps(data.closed_cycles || [], data.recent_trades || [], data.active_positions || {});
    renderChartBotSymbolSelector(data.capital_distribution || null);
    updateManualTradePanel();
}

function renderWalletPortfolio(wallet) {
    const totalUsdEl = document.getElementById('wallet-total-usd');
    const breakdownSubEl = document.getElementById('wallet-breakdown-subtext');
    const goalBadgeEl = document.getElementById('wallet-goal-badge');
    const summaryLineEl = document.getElementById('wallet-summary-line');
    const goalPctTextEl = document.getElementById('wallet-goal-pct-text');
    const goalBarEl = document.getElementById('wallet-goal-bar');
    const assetsGridEl = document.getElementById('wallet-assets-grid');

    if (!totalUsdEl || !assetsGridEl) return;

    const totalUsd = wallet.total_usd || 0.0;
    const freeStable = wallet.free_stable_usd || 0.0;
    const investedCrypto = wallet.invested_crypto_usd || 0.0;
    const lockedUsd = wallet.locked_usd || 0.0;
    const goalUsd = wallet.goal_usd || 100.0;
    const goalPct = wallet.goal_progress_pct || Math.min(100.0, (totalUsd / goalUsd) * 100.0);
    const assets = wallet.assets || [];

    totalUsdEl.textContent = `$${totalUsd.toFixed(2)}`;
    breakdownSubEl.textContent = `Libre: $${freeStable.toFixed(2)} USDC | En Cripto: $${investedCrypto.toFixed(2)}`;

    if (goalBadgeEl) {
        goalBadgeEl.textContent = `Meta $${goalUsd.toFixed(0)} USDC: $${totalUsd.toFixed(2)} (${goalPct.toFixed(1)}%)`;
    }

    if (summaryLineEl) {
        const lockedText = lockedUsd > 0.01 ? ` | En órdenes: $${lockedUsd.toFixed(2)}` : '';
        summaryLineEl.textContent = `Liquidez Libre (Stablecoins): $${freeStable.toFixed(2)} | Activos Cripto: $${investedCrypto.toFixed(2)}${lockedText}`;
    }

    if (goalPctTextEl) {
        const remaining = Math.max(0.0, goalUsd - totalUsd);
        goalPctTextEl.textContent = remaining > 0
            ? `${goalPct.toFixed(1)}% completado (Faltan $${remaining.toFixed(2)} para $${goalUsd.toFixed(0)})`
            : `🎉 ¡Meta de $${goalUsd.toFixed(0)} USDC alcanzada!`;
    }

    if (goalBarEl) {
        const stablePctOfGoal = Math.min(100, (freeStable / goalUsd) * 100);
        const cryptoPctOfGoal = Math.min(100 - stablePctOfGoal, (investedCrypto / goalUsd) * 100);
        goalBarEl.innerHTML = `
            <div title="Liquidez Stablecoins: $${freeStable.toFixed(2)}" style="width: ${stablePctOfGoal}%; background: #10b981; transition: width 0.5s ease;"></div>
            <div title="Invertido en Cripto: $${investedCrypto.toFixed(2)}" style="width: ${cryptoPctOfGoal}%; background: #f59e0b; transition: width 0.5s ease;"></div>
        `;
    }

    assetsGridEl.innerHTML = '';
    if (assets.length === 0) {
        assetsGridEl.innerHTML = '<div class="loading-placeholder">No se encontraron activos con saldo en Binance Spot.</div>';
        return;
    }

    const coinIcons = {
        USDC: '💵',
        USDT: '💵',
        BTC: '₿',
        ETH: '💎',
        SOL: '🟣',
        BNB: '🟡'
    };

    assets.forEach(item => {
        const icon = coinIcons[item.asset] || '🪙';
        const isStable = item.is_stable;
        const inBotPos = item.in_bot_position;

        let badgeClass = 'ranging';
        let badgeLabel = 'RESERVA SPOT';
        if (isStable) {
            badgeClass = 'trending';
            badgeLabel = 'LIQUIDEZ BASE';
        } else if (inBotPos) {
            badgeClass = 'highvolatility';
            badgeLabel = 'POSICIÓN BOT ACTIVA';
        }

        const qtyDecimals = isStable ? 2 : (item.total < 0.001 ? 8 : (item.total < 1 ? 6 : 4));
        const priceDecimals = item.price_usd >= 100 ? 2 : (item.price_usd >= 1 ? 4 : 6);

        let pnlRowHtml = '';
        if (!isStable && item.entry_price) {
            const pnlVal = item.unrealized_pnl_pct || 0.0;
            const pnlColor = pnlVal >= 0 ? 'var(--accent-green)' : 'var(--accent-red)';
            pnlRowHtml = `
                <div style="display: flex; justify-content: space-between; padding-top: 0.2rem; border-top: 1px solid rgba(255,255,255,0.04);">
                    <span class="strategy-label">Entrada Bot / PnL:</span>
                    <span style="font-weight: 700; color: ${pnlColor};">$${item.entry_price.toFixed(priceDecimals)} (${pnlVal >= 0 ? '+' : ''}${pnlVal.toFixed(2)}%)</span>
                </div>
            `;
        }

        const card = document.createElement('div');
        card.className = 'symbol-card' + (!isStable ? ' clickable-card' : '');
        if (!isStable) {
            card.title = `Clic para ver análisis y detalles de ${item.asset}`;
            card.onclick = () => openSymbolModal(item.asset + 'USDC');
        }
        card.innerHTML = `
            <div class="symbol-header">
                <span class="symbol-name">${icon} ${item.asset}</span>
                <span class="regime-tag ${badgeClass}">${badgeLabel}</span>
            </div>
            <div style="display: flex; justify-content: space-between; align-items: baseline; margin: 0.15rem 0;">
                <span style="font-size: 1.45rem; font-weight: 800; color: var(--text-primary);">$${item.usd_value.toFixed(2)}</span>
                <span style="font-size: 0.8rem; font-weight: 600; color: var(--accent-blue);">${(item.allocation_pct || 0).toFixed(1)}% del total</span>
            </div>
            <div style="display: flex; flex-direction: column; gap: 0.3rem; font-size: 0.8rem;">
                <div style="display: flex; justify-content: space-between;">
                    <span class="strategy-label">Cantidad Total:</span>
                    <span style="font-weight: 600; color: #e5e7eb;">${item.total.toFixed(qtyDecimals)} ${item.asset}</span>
                </div>
                <div style="display: flex; justify-content: space-between;">
                    <span class="strategy-label">Disponible / En Orden:</span>
                    <span style="color: var(--text-secondary);">${item.free.toFixed(qtyDecimals)} / ${item.locked.toFixed(qtyDecimals)}</span>
                </div>
                <div style="display: flex; justify-content: space-between;">
                    <span class="strategy-label">Precio Mercado:</span>
                    <span style="color: var(--text-secondary);">$${item.price_usd.toFixed(priceDecimals)}</span>
                </div>
                ${pnlRowHtml}
            </div>
        `;
        assetsGridEl.appendChild(card);
    });
}

function renderMLInsights(ml) {
    const modelsCountEl = document.getElementById('ai-models-count');
    const cvAccEl = document.getElementById('ai-cv-accuracy');
    const liveAccEl = document.getElementById('ai-live-accuracy');
    const liveEvalSubEl = document.getElementById('ai-live-evaluated-sub');
    const vetoesCountEl = document.getElementById('ai-vetoes-count');
    const vetoesSavedSubEl = document.getElementById('ai-vetoes-saved-sub');
    const aiSymbolsGrid = document.getElementById('ai-symbols-grid');
    const aiDecisionsTbody = document.getElementById('ai-decisions-tbody');
    const aiBadge = document.getElementById('ai-engine-badge');

    if (!modelsCountEl || !aiSymbolsGrid) return;

    if (aiBadge) {
        aiBadge.textContent = ml.enabled ? 'ENSEMBLE ACTIVO' : 'MODO PASIVO';
        aiBadge.className = `regime-tag ${ml.enabled ? 'trending' : 'ranging'}`;
    }

    modelsCountEl.textContent = `${ml.models_active || 0} Pares`;
    cvAccEl.textContent = `${(ml.avg_cv_accuracy || 0).toFixed(1)}%`;

    if (ml.live_accuracy_pct !== null && ml.live_accuracy_pct !== undefined) {
        liveAccEl.textContent = `${ml.live_accuracy_pct.toFixed(1)}%`;
        liveAccEl.className = `stat-value ${ml.live_accuracy_pct >= 50 ? 'positive' : 'negative'}`;
        liveEvalSubEl.textContent = `${ml.live_correct_total || 0} aciertos de ${ml.live_evaluated_total || 0} verificadas`;
    } else {
        liveAccEl.textContent = 'En observación';
        liveAccEl.className = 'stat-value';
        liveEvalSubEl.textContent = 'Verificando barreras en próximas velas 1m...';
    }

    vetoesCountEl.textContent = ml.vetoes_total || 0;
    vetoesSavedSubEl.textContent = `${ml.vetoes_saved || 0} caídas evitadas con éxito`;

    // Render per-symbol AI cards
    const symMap = ml.symbols || {};
    const symKeys = Object.keys(symMap);
    aiSymbolsGrid.innerHTML = '';

    if (symKeys.length === 0) {
        aiSymbolsGrid.innerHTML = '<div class="loading-placeholder">Entrenando modelos locales...</div>';
    } else {
        symKeys.forEach(sym => {
            const s = symMap[sym];
            const sig = (s.latest_signal || 'HOLD').toUpperCase();
            const sigBadgeClass = sig === 'BUY' ? 'buy' : (sig === 'SELL' ? 'sell' : 'unknown');
            const buyProb = s.buy_prob || 0;
            const sellProb = s.sell_prob || 0;
            const obi = s.obi || 0;
            const obiColor = obi > 0.15 ? 'var(--accent-green)' : (obi < -0.15 ? 'var(--accent-red)' : 'var(--text-secondary)');
            const obiLabel = obi > 0.25 ? 'Fuerte Compra' : (obi < -0.35 ? 'Muro de Venta (Veto)' : 'Equilibrado');
            const liveText = s.live_evaluated > 0
                ? `${s.live_accuracy.toFixed(1)}% (${s.live_correct}/${s.live_evaluated})`
                : `CV: ${s.cv_accuracy.toFixed(1)}%`;

            const card = document.createElement('div');
            card.className = 'symbol-card clickable-card';
            card.title = `Clic para ver análisis y detalles de ${sym}`;
            card.onclick = () => openSymbolModal(sym);
            card.innerHTML = `
                <div class="symbol-header">
                    <span class="symbol-name">${sym}</span>
                    <span class="side-badge ${sigBadgeClass}">${sig} (${(s.latest_confidence || 0).toFixed(0)}%)</span>
                </div>
                <div style="display: flex; flex-direction: column; gap: 0.45rem; font-size: 0.8rem;">
                    <div>
                        <div style="display: flex; justify-content: space-between; margin-bottom: 0.2rem;">
                            <span style="color: var(--accent-green); font-weight: 600;">P(Take Profit): ${buyProb.toFixed(1)}%</span>
                            <span style="color: var(--accent-red); font-weight: 600;">P(Stop Loss): ${sellProb.toFixed(1)}%</span>
                        </div>
                        <div style="display: flex; height: 7px; border-radius: 4px; overflow: hidden; background: rgba(255,255,255,0.08);">
                            <div style="width: ${Math.min(100, buyProb)}%; background: var(--accent-green);"></div>
                            <div style="width: ${Math.max(0, 100 - buyProb - sellProb)}%; background: rgba(156,163,175,0.35);"></div>
                            <div style="width: ${Math.min(100, sellProb)}%; background: var(--accent-red);"></div>
                        </div>
                    </div>
                    <div style="display: flex; justify-content: space-between; padding-top: 0.25rem; border-top: 1px solid rgba(255,255,255,0.04);">
                        <span class="strategy-label">Order Book (OBI):</span>
                        <span style="font-weight: 600; color: ${obiColor};">${obi >= 0 ? '+' : ''}${obi.toFixed(2)} (${obiLabel})</span>
                    </div>
                    <div style="display: flex; justify-content: space-between;">
                        <span class="strategy-label">Precisión Acierto:</span>
                        <span style="font-weight: 600; color: #e5e7eb;">${liveText}</span>
                    </div>
                    <div style="display: flex; justify-content: space-between;">
                        <span class="strategy-label">Muestras / Mecha Compra:</span>
                        <span style="color: var(--text-secondary);">${s.n_samples || 0} velas | ${Math.min(100, Math.max(0, (s.buying_pressure_wick > 100 ? s.buying_pressure_wick / 100 : (s.buying_pressure_wick || 50)))).toFixed(0)}%</span>
                    </div>
                    ${s.kronos ? `
                    <div style="margin-top: 0.35rem; padding-top: 0.35rem; border-top: 1px dashed rgba(147, 51, 234, 0.4); display: flex; justify-content: space-between; align-items: center;">
                        <span style="font-size: 0.76rem; color: #c084fc; font-weight: 600;">🧠 4to Cerebro (Kronos):</span>
                        <span style="font-size: 0.76rem; font-weight: 700; color: ${s.kronos.direction === 'BULLISH' ? 'var(--accent-green)' : (s.kronos.direction === 'BEARISH' ? 'var(--accent-red)' : 'var(--accent-yellow)')};">
                            ${s.kronos.direction} (${s.kronos.expected_pct >= 0 ? '+' : ''}${s.kronos.expected_pct}%)
                        </span>
                    </div>` : ''}
                </div>
            `;
            aiSymbolsGrid.appendChild(card);
        });
    }

    // Render recent AI decisions audit table
    if (aiDecisionsTbody) {
        const decisions = ml.recent_decisions || [];
        aiDecisionsTbody.innerHTML = '';
        if (decisions.length === 0) {
            aiDecisionsTbody.innerHTML = '<tr><td colspan="7" class="loading-placeholder">Esperando el próximo cierre de vela de 1m para registrar decisiones...</td></tr>';
        } else {
            decisions.forEach(d => {
                const sig = (d.signal || 'HOLD').toUpperCase();
                const sigBadgeClass = sig === 'BUY' ? 'buy' : (sig === 'SELL' ? 'sell' : 'unknown');
                const barsElapsed = d.bars_elapsed !== undefined ? d.bars_elapsed : 0;
                const horizon = d.horizon || 10;
                let verdictHtml = `<span style="color: var(--accent-yellow); font-weight: 600;">⏳ Evaluando (${barsElapsed}/${horizon}m)...</span>`;
                if (d.verified) {
                    if (d.is_correct) {
                        verdictHtml = `<span style="color: var(--accent-green); font-weight: 700;">✅ ACERTÓ (${d.actual_outcome})</span>`;
                    } else {
                        verdictHtml = `<span style="color: var(--accent-red); font-weight: 700;">❌ FALLÓ (Real: ${d.actual_outcome})</span>`;
                    }
                }
                const obiVal = d.obi || 0;
                const row = document.createElement('tr');
                row.innerHTML = `
                    <td>${d.time || '-'}</td>
                    <td style="font-weight: 700;">${d.symbol}</td>
                    <td>$${parseFloat(d.price || 0).toFixed(4)}</td>
                    <td><span class="side-badge ${sigBadgeClass}">${sig} (${(d.confidence || 0).toFixed(0)}%)</span></td>
                    <td>
                        <span style="color: var(--accent-green); font-weight: 600;">TP: ${(d.buy_prob || 0).toFixed(1)}%</span>
                        <span style="color: var(--text-secondary); margin: 0 0.35rem;">|</span>
                        <span style="color: var(--accent-red); font-weight: 600;">SL: ${(d.sell_prob || 0).toFixed(1)}%</span>
                    </td>
                    <td style="color: ${obiVal >= 0 ? 'var(--accent-green)' : 'var(--accent-red)'}; font-weight: 600;">${obiVal >= 0 ? '+' : ''}${obiVal.toFixed(2)}</td>
                    <td>${verdictHtml}</td>
                `;
                aiDecisionsTbody.appendChild(row);
            });
        }
    }
}

let allClosedCycles = [];
let cyclesCurrentPage = 1;
const CYCLES_PAGE_SIZE = 8;

let allTrades = [];
let tradesCurrentPage = 1;
const TRADES_PAGE_SIZE = 10;

let selectedBotFilter = 'all';

function getBotBadgeHtml(botName) {
    const isScalper = (botName || 'classic').toLowerCase() === 'scalper';
    if (isScalper) {
        return '<span style="font-size: 0.66rem; padding: 2px 6px; border-radius: 5px; background: rgba(168, 85, 247, 0.22); color: #c084fc; border: 1px solid rgba(168, 85, 247, 0.4); font-weight: 700;">🟣 SCALPER</span>';
    }
    return '<span style="font-size: 0.66rem; padding: 2px 6px; border-radius: 5px; background: rgba(59, 130, 246, 0.22); color: #60a5fa; border: 1px solid rgba(59, 130, 246, 0.4); font-weight: 700;">🔵 CLÁSICO</span>';
}

function renderCapitalDistribution(dist) {
    const cardsGrid = document.getElementById('dist-cards-grid');
    if (!cardsGrid || !dist) return;

    const totalEl = document.getElementById('dist-total-portfolio');
    const allocEl = document.getElementById('dist-total-allocated');
    const resEl = document.getElementById('dist-total-reserve');
    if (totalEl) totalEl.textContent = `$${parseFloat(dist.total_portfolio_usd || 0).toFixed(2)}`;
    if (allocEl) allocEl.textContent = `$${parseFloat(dist.total_allocated_usd || 0).toFixed(2)}`;
    if (resEl) resEl.textContent = `$${parseFloat(dist.unallocated_reserve_usd || 0).toFixed(2)}`;

    const c = dist.classic || {};
    const s = dist.scalper || {};
    const r = dist.reserve || {};

    const barC = document.getElementById('dist-bar-classic');
    const barS = document.getElementById('dist-bar-scalper');
    const barR = document.getElementById('dist-bar-reserve');
    if (barC) barC.style.width = `${Math.max(0, parseFloat(c.pct_of_portfolio || 0))}%`;
    if (barS) barS.style.width = `${Math.max(0, parseFloat(s.pct_of_portfolio || 0))}%`;
    if (barR) barR.style.width = `${Math.max(0, parseFloat(r.pct_of_portfolio || 0))}%`;

    cardsGrid.innerHTML = `
        <div style="padding: 0.9rem 1rem; border-radius: 10px; background: rgba(59, 130, 246, 0.08); border: 1px solid rgba(59, 130, 246, 0.35);">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 0.45rem;">
                <strong style="color: #60a5fa; font-size: 0.92rem;">🔵 ${c.label || 'VinBot Clásico'}</strong>
                <span style="font-size: 0.72rem; padding: 2px 8px; border-radius: 999px; background: rgba(59, 130, 246, 0.22); color: #93c5fd; font-weight: 700;">${parseFloat(c.pct_of_portfolio || 0).toFixed(1)}% del total</span>
            </div>
            <div style="font-size: 1.35rem; font-weight: 800; color: #ffffff; margin-bottom: 0.35rem;">$${parseFloat(c.allocated_usd || 0).toFixed(2)} <span style="font-size: 0.75rem; color: var(--text-secondary); font-weight: 500;">(${parseFloat(c.pct_of_allocated || 0).toFixed(0)}% asignado)</span></div>
            <div style="font-size: 0.76rem; color: var(--text-secondary); line-height: 1.5;">
                Orden base: <strong style="color: #e2e8f0;">$${parseFloat(c.order_size_usd || 0).toFixed(0)}</strong> • Meta: <strong style="color: #34d399;">$${parseFloat(c.goal_usd || 0).toFixed(0)}</strong><br/>
                Pares: <strong style="color: #cbd5e1;">${(c.symbols || []).join(', ') || 'BTCUSDC, ETHUSDC, SOLUSDC'}</strong>
            </div>
        </div>
        <div style="padding: 0.9rem 1rem; border-radius: 10px; background: rgba(168, 85, 247, 0.08); border: 1px solid rgba(168, 85, 247, 0.35);">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 0.45rem;">
                <strong style="color: #c084fc; font-size: 0.92rem;">🟣 ${s.label || 'VinBot Scalper'}</strong>
                <span style="font-size: 0.72rem; padding: 2px 8px; border-radius: 999px; background: rgba(168, 85, 247, 0.22); color: #d8b4fe; font-weight: 700;">${parseFloat(s.pct_of_portfolio || 0).toFixed(1)}% del total</span>
            </div>
            <div style="font-size: 1.35rem; font-weight: 800; color: #ffffff; margin-bottom: 0.35rem;">$${parseFloat(s.allocated_usd || 0).toFixed(2)} <span style="font-size: 0.75rem; color: var(--text-secondary); font-weight: 500;">(${parseFloat(s.pct_of_allocated || 0).toFixed(0)}% asignado)</span></div>
            <div style="font-size: 0.76rem; color: var(--text-secondary); line-height: 1.5;">
                Orden base: <strong style="color: #e2e8f0;">$${parseFloat(s.order_size_usd || 0).toFixed(0)}</strong> • Piso neto: <strong style="color: #34d399;">+$${parseFloat(s.min_profit_usd || 0).toFixed(2)}</strong><br/>
                Pares: <strong style="color: #cbd5e1;">${(s.symbols || []).join(', ') || 'XRPUSDC, LINKUSDC'}${s.scanner_enabled ? ' + Hot Scanner' : ''}</strong>
            </div>
        </div>
        <div style="padding: 0.9rem 1rem; border-radius: 10px; background: rgba(245, 158, 11, 0.08); border: 1px solid rgba(245, 158, 11, 0.32);">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 0.45rem;">
                <strong style="color: #fbbf24; font-size: 0.92rem;">🟡 ${r.label || 'Colchón / Reserva Libre'}</strong>
                <span style="font-size: 0.72rem; padding: 2px 8px; border-radius: 999px; background: rgba(245, 158, 11, 0.2); color: #fde68a; font-weight: 700;">${parseFloat(r.pct_of_portfolio || 0).toFixed(1)}% del total</span>
            </div>
            <div style="font-size: 1.35rem; font-weight: 800; color: #ffffff; margin-bottom: 0.35rem;">$${parseFloat(r.allocated_usd || 0).toFixed(2)} <span style="font-size: 0.75rem; color: var(--text-secondary); font-weight: 500;">sin asignar</span></div>
            <div style="font-size: 0.76rem; color: var(--text-secondary); line-height: 1.5;">
                Margen disponible en Binance para <strong style="color: #e2e8f0;">OBI Boost (1.25x)</strong>, comisiones y liquidez de respaldo.
            </div>
        </div>
    `;
}

function renderBotComparison(comp) {
    if (!comp) return;

    const targets = [
        { cardsEl: document.getElementById('bot-comparison-cards'), verdictEl: document.getElementById('bot-comparison-verdict') },
        { cardsEl: document.getElementById('overview-bot-cards'), verdictEl: document.getElementById('overview-bot-verdict') },
    ];

    const bots = [
        { key: 'classic', data: comp.classic, icon: '🔵', accent: 'rgba(59, 130, 246, 0.45)', titleColor: '#60a5fa' },
        { key: 'scalper', data: comp.scalper, icon: '🟣', accent: 'rgba(168, 85, 247, 0.45)', titleColor: '#c084fc' }
    ];

    const cardsHtml = bots.map(b => {
        const d = b.data || {};
        const isWinner = comp.winner === b.key;
        const recPnl = parseFloat(d.recent_net_pnl || 0);
        const recRoi = parseFloat(d.recent_roi_pct || 0);
        const totPnl = parseFloat(d.net_pnl || 0);
        const recColor = recPnl >= 0 ? 'var(--accent-green)' : 'var(--accent-red)';
        const totColor = totPnl >= 0 ? 'var(--accent-green)' : 'var(--accent-red)';
        const winnerBadge = isWinner
            ? '<span style="font-size: 0.68rem; padding: 2px 8px; border-radius: 999px; background: rgba(16, 185, 129, 0.22); color: #34d399; border: 1px solid rgba(16, 185, 129, 0.45); font-weight: 800;">🏆 MÁS EFECTIVO</span>'
            : '';

        const recWins = parseInt(d.recent_wins || 0, 10);
        const recCycles = parseInt(d.recent_cycles || 0, 10);
        const recLosses = Math.max(0, recCycles - recWins);
        const totWins = parseInt(d.wins || 0, 10);
        const totLosses = parseInt(d.losses || 0, 10);

        return `
            <div style="padding: 0.9rem 1rem; border-radius: 10px; background: rgba(255,255,255,0.03); border: 1px solid ${isWinner ? 'rgba(16, 185, 129, 0.45)' : b.accent};">
                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 0.65rem; gap: 0.5rem;">
                    <div style="display: flex; align-items: center; gap: 0.45rem;">
                        <span>${b.icon}</span>
                        <strong style="color: ${b.titleColor}; font-size: 0.95rem;">${d.label || b.key}</strong>
                        <span style="font-size: 0.72rem; color: var(--text-secondary);">($${parseFloat(d.capital_usd || 0).toFixed(0)})</span>
                    </div>
                    ${winnerBadge}
                </div>
                <div style="display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 0.5rem; margin-bottom: 0.6rem;">
                    <div>
                        <div style="font-size: 0.68rem; color: var(--text-secondary);">PnL Neto (v2)</div>
                        <div style="font-size: 0.96rem; font-weight: 800; color: ${recColor};">${recPnl >= 0 ? '+' : ''}$${recPnl.toFixed(4)}</div>
                    </div>
                    <div>
                        <div style="font-size: 0.68rem; color: var(--text-secondary);">ROI % (v2)</div>
                        <div style="font-size: 0.96rem; font-weight: 800; color: ${recColor};">${recRoi >= 0 ? '+' : ''}${recRoi.toFixed(2)}%</div>
                    </div>
                    <div>
                        <div style="font-size: 0.68rem; color: var(--text-secondary);">Win Rate (v2)</div>
                        <div style="font-size: 0.96rem; font-weight: 800; color: #ffffff;">${parseFloat(d.recent_win_rate || 0).toFixed(1)}%</div>
                    </div>
                    <div>
                        <div style="font-size: 0.68rem; color: var(--text-secondary);">Ganadas / Perdidas</div>
                        <div style="font-size: 0.94rem; font-weight: 800;">
                            <span style="color: var(--accent-green);">✅ ${recWins}</span>
                            <span style="color: var(--text-secondary); margin: 0 2px;">/</span>
                            <span style="color: var(--accent-red);">❌ ${recLosses}</span>
                        </div>
                    </div>
                </div>
                <div style="display: flex; justify-content: space-between; flex-wrap: wrap; gap: 0.4rem; font-size: 0.74rem; color: var(--text-secondary); border-top: 1px solid rgba(255,255,255,0.06); padding-top: 0.45rem;">
                    <span>Total Histórico: <strong style="color: var(--accent-green);">${totWins}G</strong> / <strong style="color: var(--accent-red);">${totLosses}P</strong> (<strong style="color: ${totColor};">${totPnl >= 0 ? '+' : ''}$${totPnl.toFixed(2)}</strong>)</span>
                    <span>PF: <strong style="color: #e2e8f0;">${parseFloat(d.profit_factor || 0).toFixed(2)}</strong> • Fees: $${parseFloat(d.fees || 0).toFixed(2)}</span>
                </div>
            </div>
        `;
    }).join('');

    targets.forEach(({ cardsEl, verdictEl }) => {
        if (verdictEl) {
            verdictEl.textContent = comp.winner_reason || 'Comparativa en vivo';
            if (comp.winner === 'classic') {
                verdictEl.style.background = 'rgba(59, 130, 246, 0.22)';
                verdictEl.style.color = '#60a5fa';
            } else if (comp.winner === 'scalper') {
                verdictEl.style.background = 'rgba(168, 85, 247, 0.22)';
                verdictEl.style.color = '#c084fc';
            } else {
                verdictEl.style.background = 'rgba(148, 163, 184, 0.18)';
                verdictEl.style.color = '#cbd5e1';
            }
        }
        if (cardsEl) {
            cardsEl.innerHTML = cardsHtml;
        }
    });
}

document.querySelectorAll('.bot-filter-btn').forEach(btn => {
    btn.addEventListener('click', () => {
        selectedBotFilter = btn.getAttribute('data-bot-filter') || 'all';
        document.querySelectorAll('.bot-filter-btn').forEach(b => {
            const active = b === btn;
            b.classList.toggle('btn-primary', active);
            b.classList.toggle('btn-secondary', !active);
            b.classList.toggle('active', active);
        });
        cyclesCurrentPage = 1;
        tradesCurrentPage = 1;
        renderClosedCycles();
        renderTrades();
    });
});

function renderClosedCycles(cycles) {
    const grid = document.getElementById('closed-cycles-grid');
    const paginationBar = document.getElementById('cycles-pagination-bar');
    const paginationInfo = document.getElementById('cycles-pagination-info');
    const pageDisplay = document.getElementById('cycles-page-display');
    const prevBtn = document.getElementById('cycles-prev-btn');
    const nextBtn = document.getElementById('cycles-next-btn');

    if (!grid) return;
    if (cycles !== undefined) {
        allClosedCycles = cycles || [];
    }

    const filteredCycles = selectedBotFilter === 'all'
        ? allClosedCycles
        : allClosedCycles.filter(c => (c.bot || 'classic').toLowerCase() === selectedBotFilter);

    grid.innerHTML = '';

    if (!filteredCycles || filteredCycles.length === 0) {
        grid.innerHTML = '<div class="loading-placeholder">Aún no hay ventas cerradas para este filtro.</div>';
        if (paginationBar) paginationBar.style.display = 'none';
        return;
    }

    const totalPages = Math.max(1, Math.ceil(filteredCycles.length / CYCLES_PAGE_SIZE));
    if (cyclesCurrentPage > totalPages) cyclesCurrentPage = 1;

    const startIdx = (cyclesCurrentPage - 1) * CYCLES_PAGE_SIZE;
    const endIdx = Math.min(startIdx + CYCLES_PAGE_SIZE, filteredCycles.length);
    const pageItems = filteredCycles.slice(startIdx, endIdx);

    pageItems.forEach(c => {
        const pnlUsd = c.pnl_usd || 0.0;
        const pnlPct = c.pnl_pct || 0.0;
        const isWin = pnlUsd >= 0;
        const pnlColor = isWin ? 'var(--accent-green)' : 'var(--accent-red)';
        const borderAccent = isWin ? 'rgba(16, 185, 129, 0.3)' : 'rgba(239, 68, 68, 0.3)';

        let dateStr = c.timestamp || '';
        if (c.timestamp) {
            const isoStr = c.timestamp.includes(' ') ? c.timestamp.replace(' ', 'T') : c.timestamp;
            const d = new Date(isoStr + 'Z');
            if (!isNaN(d.getTime())) dateStr = d.toLocaleString();
        }

        const detailsList = (c.matched_details || []).map(m =>
            `<div style="display: flex; justify-content: space-between; font-size: 0.78rem; color: var(--text-secondary); padding: 0.25rem 0; border-bottom: 1px solid rgba(255,255,255,0.03);">
                <span>↳ Orden Compra <b>#${m.buy_order_id}</b> (${m.qty} a $${parseFloat(m.buy_price).toFixed(2)})</span>
                <span style="color: ${m.pnl_usd >= 0 ? 'var(--accent-green)' : 'var(--accent-red)'}; font-weight: 600;">
                    ${m.pnl_usd >= 0 ? '+' : ''}$${parseFloat(m.pnl_usd).toFixed(4)} USD
                </span>
            </div>`
        ).join('') || '<div style="font-size: 0.75rem; color: var(--text-secondary);">Sin compras desglosadas.</div>';

        const card = document.createElement('div');
        card.className = 'collapsible-card';
        card.style.borderColor = borderAccent;

        card.innerHTML = `
            <div class="collapsible-header" onclick="this.parentElement.classList.toggle('expanded')">
                <div style="display: flex; align-items: center; gap: 0.75rem;">
                    <span style="font-size: 1.25rem;">🪙</span>
                    <div>
                        <div style="display: flex; align-items: center; gap: 0.5rem; flex-wrap: wrap;">
                            <span style="font-weight: 800; font-size: 1rem; color: #ffffff;">${c.symbol}</span>
                            ${getBotBadgeHtml(c.bot)}
                            <span class="regime-tag ${isWin ? 'trending' : 'highvolatility'}" style="font-size: 0.68rem; padding: 2px 6px;">
                                ${isWin ? 'GANANCIA NETA' : 'STOP LOSS'}
                            </span>
                        </div>
                        <span style="font-size: 0.75rem; color: var(--text-secondary);">Venta #${c.sell_order_id} • ${dateStr}</span>
                    </div>
                </div>
                <div style="display: flex; align-items: center; gap: 0.75rem;">
                    <div style="text-align: right;">
                        <span class="side-badge ${isWin ? 'buy' : 'sell'}" style="font-size: 0.85rem; font-weight: 800;">
                            ${isWin ? '+' : ''}$${pnlUsd.toFixed(4)} USDC (${isWin ? '+' : ''}${pnlPct.toFixed(2)}%)
                        </span>
                    </div>
                    <button class="btn btn-secondary btn-view-cycle-chart" style="padding: 0.25rem 0.6rem; font-size: 0.75rem;" title="Ver punto de entrada y salida en la gráfica">📈 Gráfica</button>
                    <span class="collapsible-chevron">▼</span>
                </div>
            </div>
            <div class="collapsible-body">
                <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 0.75rem; margin-bottom: 0.75rem; font-size: 0.82rem;">
                    <div class="detail-box">
                        <div class="detail-box-label">Compra Promedio → Venta Real</div>
                        <div class="detail-box-value" style="font-size: 0.95rem;">
                            $${parseFloat(c.avg_buy_price || 0).toFixed(2)} → <strong style="color: #60a5fa;">$${parseFloat(c.sell_price || 0).toFixed(2)}</strong>
                        </div>
                    </div>
                    <div class="detail-box">
                        <div class="detail-box-label">Capital Invertido → Recuperado</div>
                        <div class="detail-box-value" style="font-size: 0.95rem; color: ${pnlColor};">
                            $${parseFloat(c.buy_cost_usd || 0).toFixed(2)} → $${parseFloat(c.sell_value_usd || 0).toFixed(2)} USDC
                        </div>
                    </div>
                    <div class="detail-box">
                        <div class="detail-box-label">Protección de Comisiones</div>
                        <div class="detail-box-value" style="font-size: 0.85rem; color: var(--accent-green);">
                            Garantizado con BE+Fees (0.075%)
                        </div>
                    </div>
                </div>
                <div style="font-size: 0.75rem; font-weight: 700; color: #9ca3af; text-transform: uppercase; margin-bottom: 0.4rem;">
                    Compras Emparejadas FIFO (${(c.matched_details || []).length}):
                </div>
                ${detailsList}
            </div>
        `;
        const chartBtn = card.querySelector('.btn-view-cycle-chart');
        if (chartBtn) {
            chartBtn.addEventListener('click', (ev) => {
                ev.stopPropagation();
                openTradeOnChart({
                    symbol: c.symbol,
                    bot: c.bot || 'classic',
                    entryPrice: c.avg_buy_price,
                    exitPrice: c.sell_price,
                    entryTime: (c.matched_details && c.matched_details[0] && c.matched_details[0].buy_timestamp) || null,
                    exitTime: c.timestamp,
                    pnlUsd: c.pnl_usd,
                    pnlPct: c.pnl_pct,
                    label: `Ciclo #${c.sell_order_id}`
                });
            });
        }
        grid.appendChild(card);
    });

    if (paginationBar) {
        paginationBar.style.display = totalPages > 1 ? 'flex' : 'none';
        if (paginationInfo) {
            paginationInfo.textContent = `Mostrando ${startIdx + 1} - ${endIdx} de ${allClosedCycles.length} ciclos cerrados`;
        }
        if (pageDisplay) {
            pageDisplay.textContent = `Pág. ${cyclesCurrentPage} de ${totalPages}`;
        }
        if (prevBtn) {
            prevBtn.disabled = (cyclesCurrentPage <= 1);
            prevBtn.onclick = () => {
                if (cyclesCurrentPage > 1) {
                    cyclesCurrentPage--;
                    renderClosedCycles();
                }
            };
        }
        if (nextBtn) {
            nextBtn.disabled = (cyclesCurrentPage >= totalPages);
            nextBtn.onclick = () => {
                if (cyclesCurrentPage < totalPages) {
                    cyclesCurrentPage++;
                    renderClosedCycles();
                }
            };
        }
    }
}

// Render Trades List inside the Table with Pagination
function renderTrades(trades) {
    if (trades !== undefined) {
        allTrades = trades || [];
    }
    tradesTbody.innerHTML = '';

    const paginationBar = document.getElementById('trades-pagination-bar');
    const paginationInfo = document.getElementById('trades-pagination-info');
    const pageDisplay = document.getElementById('trades-page-display');
    const prevBtn = document.getElementById('trades-prev-btn');
    const nextBtn = document.getElementById('trades-next-btn');

    const filteredTrades = selectedBotFilter === 'all'
        ? allTrades
        : allTrades.filter(t => (t.bot || 'classic').toLowerCase() === selectedBotFilter);

    if (!filteredTrades || filteredTrades.length === 0) {
        const msg = selectedDate
            ? `No se han registrado operaciones el día ${selectedDate}.`
            : "No se han registrado operaciones para este filtro.";
        tradesTbody.innerHTML = `<tr><td colspan="7" class="loading-placeholder">${msg}</td></tr>`;
        if (paginationBar) paginationBar.style.display = 'none';
        return;
    }

    const totalPages = Math.max(1, Math.ceil(filteredTrades.length / TRADES_PAGE_SIZE));
    if (tradesCurrentPage > totalPages) tradesCurrentPage = 1;

    const startIdx = (tradesCurrentPage - 1) * TRADES_PAGE_SIZE;
    const endIdx = Math.min(startIdx + TRADES_PAGE_SIZE, filteredTrades.length);
    const pageTrades = filteredTrades.slice(startIdx, endIdx);

    pageTrades.forEach(trade => {
        const row = document.createElement('tr');

        // Format timestamp (ISO to local date-time)
        let dateStr = 'N/A';
        if (trade.timestamp) {
            const isoStr = trade.timestamp.includes(' ') ? trade.timestamp.replace(' ', 'T') : trade.timestamp;
            const d = new Date(isoStr + 'Z');
            dateStr = isNaN(d.getTime()) ? trade.timestamp : d.toLocaleString();
        }

        const side = (trade.side || 'BUY').toUpperCase();
        const price = parseFloat(trade.price || 0);
        const qty = parseFloat(trade.quantity || 0);
        const valUsd = trade.order_value_usd !== undefined ? parseFloat(trade.order_value_usd) : (price * qty);

        // Linked Buy <-> Sell text
        const linkedHtml = trade.linked_text
            ? `<div style="font-size: 0.75rem; color: var(--text-secondary); margin-top: 0.2rem; font-weight: 600;">${trade.linked_text}</div>`
            : '';

        // Buy -> Sell price comparison cell
        let priceComparisonHtml = `$${price.toFixed(2)}`;
        if (side === 'SELL' && trade.buy_price) {
            priceComparisonHtml = `
                <div><span style="color: var(--text-secondary); font-size: 0.78rem;">Compra Prom:</span> $${parseFloat(trade.buy_price).toFixed(2)}</div>
                <div style="font-weight: 700; color: #f3f4f6;"><span style="color: var(--text-secondary); font-size: 0.78rem;">Venta Real:</span> $${price.toFixed(2)}</div>
            `;
        } else if (side === 'BUY' && trade.sell_price) {
            const sLabel = trade.trade_status === 'SOLD' ? 'Vendida a:' : 'Actual:';
            priceComparisonHtml = `
                <div style="font-weight: 700; color: #f3f4f6;"><span style="color: var(--text-secondary); font-size: 0.78rem;">Compra:</span> $${price.toFixed(2)}</div>
                <div><span style="color: var(--text-secondary); font-size: 0.78rem;">${sLabel}</span> $${parseFloat(trade.sell_price).toFixed(2)}</div>
            `;
        }

        // Real PnL cell
        let pnlHtml = '<span style="color: var(--text-secondary);">-</span>';
        if (trade.pnl_usd !== null && trade.pnl_usd !== undefined) {
            const pnlUsd = parseFloat(trade.pnl_usd);
            const pnlPct = parseFloat(trade.pnl_pct || 0);
            const isPos = pnlUsd >= 0;
            const color = isPos ? 'var(--accent-green)' : 'var(--accent-red)';
            let statusTag = '';
            if (side === 'SELL') {
                const feeTxt = (trade.fee_usd !== null && trade.fee_usd !== undefined)
                    ? ` • Fee: <span style="color:#fbbf24;">-$${parseFloat(trade.fee_usd).toFixed(4)}</span>`
                    : '';
                statusTag = `<div style="font-size: 0.72rem; color: var(--text-secondary);">Ganancia Real Cierre${feeTxt}</div>`;
            } else if (trade.trade_status === 'SOLD') {
                statusTag = `<div style="font-size: 0.72rem; color: var(--text-secondary);">Cerrada en #${(trade.linked_order_ids || [])[0] || ''}</div>`;
            } else {
                statusTag = '<div style="font-size: 0.72rem; color: #60a5fa;">PnL Flotante (Abierta)</div>';
            }
            pnlHtml = `
                <div style="font-weight: 700; color: ${color};">
                    ${isPos ? '+' : ''}$${pnlUsd.toFixed(4)} USDC (${isPos ? '+' : ''}${pnlPct.toFixed(2)}%)
                </div>
                ${statusTag}
            `;
        }

        row.style.cursor = 'pointer';
        row.title = `Clic para ver punto de entrada de ${trade.symbol} en la gráfica`;
        row.innerHTML = `
            <td>${dateStr}</td>
            <td>
                <div style="font-weight: 700;">#${trade.order_id}</div>
                ${linkedHtml}
            </td>
            <td>
                <div style="display: flex; align-items: center; gap: 0.4rem;">
                    <span style="font-weight: 600;">${trade.symbol}</span>
                    <span style="font-size: 0.72rem; color: #93c5fd;" title="Ver en gráfica">📈</span>
                </div>
                <div style="margin-top: 3px;">${getBotBadgeHtml(trade.bot)}</div>
            </td>
            <td><span class="side-badge ${side.toLowerCase()}">${side}</span></td>
            <td>${priceComparisonHtml}</td>
            <td>
                <div style="font-weight: 600;">${qty.toFixed(5)}</div>
                <div style="font-size: 0.76rem; color: var(--text-secondary);">$${valUsd.toFixed(2)} USDC</div>
            </td>
            <td>${pnlHtml}</td>
        `;
        row.addEventListener('click', () => {
            const isBuy = side === 'BUY';
            openTradeOnChart({
                symbol: trade.symbol,
                bot: trade.bot || 'classic',
                entryPrice: isBuy ? price : (trade.buy_price || trade.avg_buy_price || 0),
                exitPrice: isBuy ? (trade.trade_status === 'SOLD' ? trade.sell_price : 0) : price,
                entryTime: isBuy ? trade.timestamp : ((trade.matched_details && trade.matched_details[0] && trade.matched_details[0].buy_timestamp) || null),
                exitTime: isBuy ? null : trade.timestamp,
                pnlUsd: trade.pnl_usd,
                pnlPct: trade.pnl_pct,
                label: `Orden ${side} #${trade.order_id}`
            });
        });
        tradesTbody.appendChild(row);
    });

    if (paginationBar) {
        paginationBar.style.display = totalPages > 1 ? 'flex' : 'none';
        if (paginationInfo) {
            paginationInfo.textContent = `Mostrando ${startIdx + 1} - ${endIdx} de ${allTrades.length} órdenes`;
        }
        if (pageDisplay) {
            pageDisplay.textContent = `Pág. ${tradesCurrentPage} de ${totalPages}`;
        }
        if (prevBtn) {
            prevBtn.disabled = (tradesCurrentPage <= 1);
            prevBtn.onclick = () => {
                if (tradesCurrentPage > 1) {
                    tradesCurrentPage--;
                    renderTrades();
                }
            };
        }
        if (nextBtn) {
            nextBtn.disabled = (tradesCurrentPage >= totalPages);
            nextBtn.onclick = () => {
                if (tradesCurrentPage < totalPages) {
                    tradesCurrentPage++;
                    renderTrades();
                }
            };
        }
    }
}

// Fallback visual state when the server cannot be reached
function setOfflineUI() {
    statusIndicator.className = 'status-indicator offline';
    statusText.textContent = 'Error de conexión';
    tradeAllowedEl.textContent = 'Sin respuesta del bot';
    tradeAllowedEl.style.color = 'var(--accent-red)';
}

// Show animated Toast notifications for strategy switching
function showToast(title, message) {
    const toast = document.createElement('div');
    toast.className = 'toast';
    toast.innerHTML = `
        <div class="toast-header">
            <span>${title}</span>
            <span style="font-size: 0.75rem; cursor: pointer;" onclick="this.parentElement.parentElement.remove()">✕</span>
        </div>
        <div class="toast-body">${message}</div>
    `;

    toastContainer.appendChild(toast);

    // Auto-remove toast after 6 seconds
    setTimeout(() => {
        toast.classList.add('fade-out');
        toast.addEventListener('animationend', () => {
            toast.remove();
        });
    }, 6000);
}

// --- Event Handlers & Control Triggers ---

// Listen for Date Filter changes
filterDateInput.addEventListener('change', (e) => {
    selectedDate = e.target.value;
    tradesCurrentPage = 1;
    cyclesCurrentPage = 1;
    if (selectedDate) {
        fetchFilteredTrades();
    } else {
        fetchMetrics();
    }
});

// Clear Date Filter
btnClearFilter.addEventListener('click', () => {
    filterDateInput.value = '';
    selectedDate = '';
    tradesCurrentPage = 1;
    cyclesCurrentPage = 1;
    fetchMetrics();
});

// Start or Stop Bot Execution
btnToggleBot.addEventListener('click', async () => {
    const action = isBotRunning ? 'stop' : 'start';
    const actionSpanish = isBotRunning ? 'DETENER' : 'INICIAR';

    if (!confirm(`¿Estás seguro de que deseas ${actionSpanish} el bot de trading?`)) {
        return;
    }

    try {
        const response = await fetch(`/api/v1/dashboard/bot/${action}`, { method: 'POST' });
        if (response.ok) {
            showToast(`Bot Actualizado`, `Se ejecutó el comando para ${actionSpanish} el bot.`);
            fetchMetrics();
        } else {
            alert('Error al enviar comando al bot.');
        }
    } catch (e) {
        alert('Error de red al intentar contactar al bot.');
    }
});

// Reset Operations and metrics
btnResetOps.addEventListener('click', async () => {
    if (!confirm('🚨 ¡ATENCIÓN! ¿Estás seguro de que deseas REINICIAR todas las estadísticas, PnL diario y limpiar el estado de posiciones abiertas? Esto no cerrará las órdenes en Binance.')) {
        return;
    }

    try {
        const response = await fetch('/api/v1/dashboard/reset-operations', { method: 'POST' });
        if (response.ok) {
            showToast('Operaciones Reiniciadas', 'Las métricas, posiciones abiertas y PnL se han limpiado.');
            fetchMetrics();
        } else {
            alert('Error al reiniciar operaciones.');
        }
    } catch (e) {
        alert('Error de red al intentar reiniciar operaciones.');
    }
});

// Logout flow
btnLogout.addEventListener('click', async () => {
    if (!confirm('¿Deseas cerrar tu sesión?')) {
        return;
    }

    try {
        const response = await fetch('/api/v1/dashboard/logout', { method: 'POST' });
        if (response.ok) {
            window.location.href = 'login.html';
        }
    } catch (e) {
        window.location.href = 'login.html'; // Force redirect
    }
});

// --- Historical Chart State & Logic ---
let chartInstance = null;
let currentChartSymbol = 'BTCUSDC';
let currentChartInterval = '1h';
let currentChartType = 'area'; // 'area' or 'candlestick'
let selectedChartTrade = null; // { symbol, bot, entryPrice, exitPrice, slPrice, entryTime, exitTime, pnlUsd, pnlPct, label }

// DOM elements for Chart
const chartBotSymbolSelect = document.getElementById('chart-bot-symbol-select');
const chartSymbolSearch = document.getElementById('chart-symbol-search');
const chartIntervalSelect = document.getElementById('chart-interval-select');
const btnChartArea = document.getElementById('btn-chart-area');
const btnChartCandle = document.getElementById('btn-chart-candle');
const chartLoadingOverlay = document.getElementById('chart-loading-overlay');
const btnClearChartMarker = document.getElementById('btn-clear-chart-marker');

let monitoredSymbolsByBot = {
    classic: ['BTCUSDC', 'ETHUSDC', 'SOLUSDC', 'SUIUSDC'],
    scalper: ['XRPUSDC', 'LINKUSDC', 'DOGEUSDC']
};

function getSymbolMonitoringBot(symbol) {
    const clean = String(symbol || '').trim().toUpperCase();
    if ((monitoredSymbolsByBot.classic || []).includes(clean)) return 'classic';
    if ((monitoredSymbolsByBot.scalper || []).includes(clean)) return 'scalper';
    return null;
}

function updateChartActiveSymbolUI() {
    const badgeEl = document.getElementById('chart-active-symbol-badge');
    const clean = String(currentChartSymbol || 'BTCUSDC').toUpperCase();
    const bot = getSymbolMonitoringBot(clean);

    if (badgeEl) {
        if (bot === 'classic') {
            badgeEl.textContent = `${clean} • 🔵 Monitoreada por Clásico`;
            badgeEl.style.background = 'rgba(59, 130, 246, 0.22)';
            badgeEl.style.color = '#93c5fd';
            badgeEl.style.border = '1px solid rgba(59, 130, 246, 0.45)';
        } else if (bot === 'scalper') {
            badgeEl.textContent = `${clean} • 🟣 Monitoreada por Scalper`;
            badgeEl.style.background = 'rgba(168, 85, 247, 0.22)';
            badgeEl.style.color = '#d8b4fe';
            badgeEl.style.border = '1px solid rgba(168, 85, 247, 0.45)';
        } else {
            badgeEl.textContent = `${clean} • ⚪ Consulta libre (No monitoreada)`;
            badgeEl.style.background = 'rgba(148, 163, 184, 0.16)';
            badgeEl.style.color = '#cbd5e1';
            badgeEl.style.border = '1px solid rgba(148, 163, 184, 0.32)';
        }
    }

    if (chartBotSymbolSelect) {
        const hasOpt = Array.from(chartBotSymbolSelect.options).some(o => o.value === clean);
        if (hasOpt) chartBotSymbolSelect.value = clean;
    }

    const barEl = document.getElementById('chart-bot-symbols-bar');
    if (barEl) {
        barEl.querySelectorAll('.chart-bot-chip').forEach(chip => {
            const isSel = chip.dataset.symbol === clean;
            const isScalper = chip.dataset.bot === 'scalper';
            chip.style.boxShadow = isSel ? `0 0 0 2px ${isScalper ? '#c084fc' : '#60a5fa'}` : 'none';
            chip.style.opacity = isSel ? '1' : '0.82';
            chip.style.transform = isSel ? 'translateY(-1px)' : 'none';
        });
    }
}

function selectChartBotSymbol(sym) {
    const clean = String(sym || '').trim().toUpperCase();
    if (!clean) return;
    const livePos = lastMarketActivePositions && lastMarketActivePositions[clean];
    if (livePos) {
        selectedChartTrade = {
            symbol: clean,
            bot: livePos.bot || 'classic',
            entryPrice: parseFloat(livePos.entry_price || 0) || 0,
            exitPrice: 0,
            slPrice: parseFloat(livePos.sl_price || 0) || 0,
            tp1Price: parseFloat(livePos.tp1_price || 0) || 0,
            tp1Pct: parseFloat(livePos.tp1_pct || 0) || 0,
            tpFinalPrice: parseFloat(livePos.tp_final_price || 0) || 0,
            tpFinalPct: parseFloat(livePos.tp_final_pct || 0) || 0,
            earlyBeLocked: !!livePos.early_be_locked,
            tpHits: parseInt(livePos.tp_hits || 0, 10) || 0,
            entryTimeMs: _parseUtcTimestampMs(livePos.entry_time),
            exitTimeMs: null,
            pnlUsd: livePos.unrealized_pnl_usd,
            pnlPct: livePos.unrealized_pnl_pct,
            label: 'Posición Abierta'
        };
    } else if (selectedChartTrade && selectedChartTrade.symbol !== clean) {
        selectedChartTrade = null;
    }
    currentChartSymbol = clean;
    if (chartSymbolSearch) chartSymbolSearch.value = '';
    updateChartActiveSymbolUI();
    updateManualTradePanel();
    renderChartTradeBanner();
    renderMarketRecentOps();
    fetchHistoricalData(currentChartSymbol, currentChartInterval);
}

function renderChartBotSymbolSelector(dist) {
    if (dist) {
        const cSyms = (dist.classic && Array.isArray(dist.classic.symbols) && dist.classic.symbols.length > 0)
            ? dist.classic.symbols.map(s => String(s).toUpperCase())
            : monitoredSymbolsByBot.classic;
        const sSyms = (dist.scalper && Array.isArray(dist.scalper.symbols) && dist.scalper.symbols.length > 0)
            ? dist.scalper.symbols.map(s => String(s).toUpperCase())
            : monitoredSymbolsByBot.scalper;
        monitoredSymbolsByBot = { classic: cSyms, scalper: sSyms };
    }

    if (chartBotSymbolSelect) {
        const cOpts = (monitoredSymbolsByBot.classic || [])
            .map(s => `<option value="${s}">🔵 ${s} — Clásico</option>`).join('');
        const sOpts = (monitoredSymbolsByBot.scalper || [])
            .map(s => `<option value="${s}">🟣 ${s} — Scalper</option>`).join('');
        const nextHtml = `
            <optgroup label="🔵 VinBot Clásico (Core)">${cOpts}</optgroup>
            <optgroup label="🟣 VinBot Scalper (Satellite)">${sOpts}</optgroup>
        `;
        if (chartBotSymbolSelect.dataset.sig !== nextHtml) {
            chartBotSymbolSelect.innerHTML = nextHtml;
            chartBotSymbolSelect.dataset.sig = nextHtml;
        }
    }

    const barEl = document.getElementById('chart-bot-symbols-bar');
    if (barEl) {
        const allChips = [
            ...(monitoredSymbolsByBot.classic || []).map(s => ({ sym: s, bot: 'classic' })),
            ...(monitoredSymbolsByBot.scalper || []).map(s => ({ sym: s, bot: 'scalper' }))
        ];
        const sig = allChips.map(x => `${x.bot}:${x.sym}`).join(',');
        if (barEl.dataset.sig !== sig) {
            barEl.dataset.sig = sig;
            barEl.innerHTML = '<span style="font-size: 0.74rem; color: var(--text-secondary); margin-right: 0.25rem; font-weight: 600;">Monitoreadas:</span>';
            allChips.forEach(({ sym, bot }) => {
                const isScalper = bot === 'scalper';
                const chip = document.createElement('button');
                chip.type = 'button';
                chip.className = 'chart-bot-chip';
                chip.dataset.symbol = sym;
                chip.dataset.bot = bot;
                chip.style.cssText = `
                    padding: 0.25rem 0.65rem;
                    border-radius: 999px;
                    font-size: 0.74rem;
                    font-weight: 700;
                    cursor: pointer;
                    border: 1px solid ${isScalper ? 'rgba(168, 85, 247, 0.45)' : 'rgba(59, 130, 246, 0.45)'};
                    background: ${isScalper ? 'rgba(168, 85, 247, 0.16)' : 'rgba(59, 130, 246, 0.16)'};
                    color: ${isScalper ? '#d8b4fe' : '#93c5fd'};
                    transition: all 0.15s ease;
                `;
                chip.title = `Ver gráfica de ${sym} (${isScalper ? 'Monitoreada por Scalper' : 'Monitoreada por Clásico'})`;
                chip.textContent = `${isScalper ? '🟣' : '🔵'} ${sym}`;
                chip.addEventListener('click', () => selectChartBotSymbol(sym));
                barEl.appendChild(chip);
            });
        }
    }

    updateChartActiveSymbolUI();
}

function updateManualTradePanel() {
    const symEl = document.getElementById('manual-trade-symbol');
    const usdcEl = document.getElementById('manual-trade-usdc-avail');
    const baseEl = document.getElementById('manual-trade-base-avail');
    if (!symEl) return;

    const clean = String(currentChartSymbol || 'BTCUSDC').toUpperCase();
    symEl.textContent = clean;

    const quoteAsset = clean.endsWith('USDT') ? 'USDT' : 'USDC';
    const baseAsset = clean.replace(/USDC$|USDT$/, '');
    const assets = (lastDashboardData && lastDashboardData.wallet && lastDashboardData.wallet.assets) || [];

    const quoteObj = assets.find(a => String(a.asset || '').toUpperCase() === quoteAsset);
    const quoteFree = quoteObj ? parseFloat(quoteObj.free || quoteObj.total || 0) : 0;
    if (usdcEl) usdcEl.textContent = `$${quoteFree.toFixed(2)} ${quoteAsset}`;

    const baseObj = assets.find(a => String(a.asset || '').toUpperCase() === baseAsset);
    const livePos = lastMarketActivePositions && lastMarketActivePositions[clean];
    const baseQty = livePos ? parseFloat(livePos.quantity || 0) : (baseObj ? parseFloat(baseObj.free || 0) : 0);
    const baseUsd = livePos ? parseFloat(livePos.value_usd || 0) : (baseObj ? parseFloat(baseObj.value_usd || 0) : 0);
    if (baseEl) {
        baseEl.textContent = baseQty > 0
            ? `${baseQty.toFixed(baseQty >= 1 ? 4 : 6)} ${baseAsset} ($${baseUsd.toFixed(2)})`
            : `0 ${baseAsset}`;
    }
}

document.querySelectorAll('.manual-amt-preset').forEach(btn => {
    btn.addEventListener('click', () => {
        const amtInput = document.getElementById('manual-buy-amount');
        if (amtInput) amtInput.value = btn.dataset.amt || '15';
    });
});

const btnManualBuy = document.getElementById('btn-manual-buy');
if (btnManualBuy) {
    btnManualBuy.addEventListener('click', async () => {
        const sym = String(currentChartSymbol || 'BTCUSDC').toUpperCase();
        const amtInput = document.getElementById('manual-buy-amount');
        const amountUsd = parseFloat(amtInput ? amtInput.value : '15') || 0;
        if (amountUsd < 6) {
            alert('El monto mínimo de compra es $6.00 USDC.');
            return;
        }
        if (!confirm(`🟢 ¿Confirmas COMPRAR $${amountUsd.toFixed(2)} de ${sym} a precio de mercado?\n\nLa posición quedará protegida automáticamente con Stop Loss (-1.5%), Auto Break-Even (+0.55%) y Take Profit.`)) {
            return;
        }
        btnManualBuy.disabled = true;
        btnManualBuy.textContent = '⏳ Comprando...';
        try {
            const resp = await fetch('/api/v1/dashboard/position/buy', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ symbol: sym, amount_usd: amountUsd })
            });
            const res = await resp.json();
            if (!resp.ok) {
                alert(`❌ Error en compra: ${res.detail || 'No se pudo ejecutar la orden.'}`);
            } else {
                showToast('🟢 Compra Manual Ejecutada', `${res.quantity} ${res.symbol} a $${res.price} (~$${res.value_usd})`);
                openTradeOnChart({
                    symbol: res.symbol,
                    bot: 'classic',
                    entryPrice: res.price,
                    exitPrice: 0,
                    slPrice: res.sl_price,
                    tpFinalPrice: res.tp_final_price,
                    tpFinalPct: res.tp_final_pct,
                    entryTime: new Date().toISOString(),
                    pnlUsd: 0,
                    pnlPct: 0,
                    label: `Compra Manual #${res.order_id}`
                });
                fetchMetrics();
            }
        } catch (err) {
            alert(`❌ Error de red: ${err.message}`);
        } finally {
            btnManualBuy.disabled = false;
            btnManualBuy.textContent = '🟢 Comprar';
        }
    });
}

const btnManualSell = document.getElementById('btn-manual-sell');
if (btnManualSell) {
    btnManualSell.addEventListener('click', async () => {
        const sym = String(currentChartSymbol || 'BTCUSDC').toUpperCase();
        if (!confirm(`🔴 ¿Confirmas VENDER el 100% disponible de ${sym} a precio de mercado?`)) {
            return;
        }
        btnManualSell.disabled = true;
        btnManualSell.textContent = '⏳ Vendiendo...';
        try {
            const resp = await fetch('/api/v1/dashboard/position/sell', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ symbol: sym })
            });
            const res = await resp.json();
            if (!resp.ok) {
                alert(`❌ Error en venta: ${res.detail || 'No se pudo ejecutar la venta.'}`);
            } else {
                showToast('🔴 Venta Manual Ejecutada', res.message || `Venta ejecutada en ${sym}`);
                selectedChartTrade = null;
                renderChartTradeBanner();
                fetchMetrics();
                fetchHistoricalData(currentChartSymbol, currentChartInterval);
            }
        } catch (err) {
            alert(`❌ Error de red: ${err.message}`);
        } finally {
            btnManualSell.disabled = false;
            btnManualSell.textContent = '🔴 Vender 100%';
        }
    });
}

if (chartBotSymbolSelect) {
    chartBotSymbolSelect.addEventListener('change', (e) => {
        selectChartBotSymbol(e.target.value);
    });
}

function _parseUtcTimestampMs(ts) {
    if (!ts) return null;
    if (typeof ts === 'number') return ts;
    const raw = String(ts).trim();
    if (!raw) return null;
    const iso = raw.includes('T') ? raw : raw.replace(' ', 'T');
    const withZone = /(Z|[+-]\d{2}:\d{2})$/.test(iso) ? iso : `${iso}Z`;
    const d = new Date(withZone);
    return isNaN(d.getTime()) ? null : d.getTime();
}

function _formatChartPrice(val) {
    const num = parseFloat(val);
    if (isNaN(num)) return '$0.00';
    return num >= 100 ? `$${num.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}` : `$${num.toFixed(4)}`;
}

function renderChartTradeBanner() {
    const banner = document.getElementById('chart-trade-banner');
    const textEl = document.getElementById('chart-trade-banner-text');
    if (!banner || !textEl) return;

    if (!selectedChartTrade || selectedChartTrade.symbol !== currentChartSymbol) {
        banner.style.display = 'none';
        return;
    }

    const t = selectedChartTrade;
    const parts = [
        `<strong style="color:#ffffff;">🎯 ${t.symbol}</strong>`,
        getBotBadgeHtml(t.bot || 'classic'),
    ];
    if (t.label) {
        parts.push(`<span style="color:var(--text-secondary);">${t.label}</span>`);
    }
    if (t.entryPrice > 0) {
        parts.push(`<span style="color:#34d399;font-weight:700;">🟢 Entrada: ${_formatChartPrice(t.entryPrice)}</span>`);
    }
    if (t.tpFinalPrice > 0) {
        const tpLbl = t.tpFinalPct > 0 ? ` (+${t.tpFinalPct.toFixed(1)}% neto)` : '';
        parts.push(`<span style="color:#22d3ee;font-weight:700;">🎯 Techo TP: ${_formatChartPrice(t.tpFinalPrice)}${tpLbl}</span>`);
    }
    if (t.exitPrice > 0) {
        parts.push(`<span style="color:#f87171;font-weight:700;">🔴 Salida: ${_formatChartPrice(t.exitPrice)}</span>`);
    }
    if (t.slPrice > 0) {
        const slTag = t.earlyBeLocked ? '🔒 BE+Fees' : '🛑 SL';
        const slCol = t.earlyBeLocked ? '#34d399' : '#fbbf24';
        parts.push(`<span style="color:${slCol};font-weight:700;">${slTag}: ${_formatChartPrice(t.slPrice)}</span>`);
    }
    if (t.pnlUsd !== null && t.pnlUsd !== undefined && !isNaN(parseFloat(t.pnlUsd))) {
        const pUsd = parseFloat(t.pnlUsd);
        const pPct = parseFloat(t.pnlPct || 0);
        const pColor = pUsd >= 0 ? '#34d399' : '#f87171';
        parts.push(`<span style="color:${pColor};font-weight:800;">PnL: ${pUsd >= 0 ? '+' : ''}$${pUsd.toFixed(4)} (${pPct >= 0 ? '+' : ''}${pPct.toFixed(2)}%)</span>`);
    }

    textEl.innerHTML = parts.join('<span style="opacity:0.35;">•</span>');
    banner.style.display = 'flex';
}

function clearChartTradeMarker() {
    selectedChartTrade = null;
    renderChartTradeBanner();
    renderMarketRecentOps();
    fetchHistoricalData(currentChartSymbol, currentChartInterval);
}

let lastMarketCycles = [];
let lastMarketTrades = [];
let lastMarketActivePositions = {};

function renderMarketRecentOps(cycles, trades, activePositions) {
    if (cycles !== undefined) lastMarketCycles = cycles || [];
    if (trades !== undefined) lastMarketTrades = trades || [];
    if (activePositions !== undefined) lastMarketActivePositions = activePositions || {};

    const listEl = document.getElementById('market-recent-ops-list');
    const countEl = document.getElementById('market-recent-ops-count');
    if (!listEl) return;

    const items = [];

    // 1. Include any active open positions first so user can inspect live entry + SL
    Object.keys(lastMarketActivePositions || {}).forEach(sym => {
        const pos = lastMarketActivePositions[sym];
        if (!pos) return;
        items.push({
            id: `open-${sym}`,
            isOpen: true,
            symbol: sym,
            bot: pos.bot || 'classic',
            entryPrice: parseFloat(pos.entry_price || 0),
            exitPrice: 0,
            slPrice: parseFloat(pos.sl_price || 0),
            tp1Price: parseFloat(pos.tp1_price || 0),
            tp1Pct: parseFloat(pos.tp1_pct || 0),
            tpFinalPrice: parseFloat(pos.tp_final_price || 0),
            tpFinalPct: parseFloat(pos.tp_final_pct || 0),
            earlyBeLocked: !!pos.early_be_locked,
            tpHits: parseInt(pos.tp_hits || 0, 10) || 0,
            entryTime: pos.entry_time || null,
            exitTime: null,
            pnlUsd: parseFloat(pos.unrealized_pnl_usd || 0),
            pnlPct: parseFloat(pos.unrealized_pnl_pct || 0),
            label: 'Posición Abierta',
            dateStr: 'En vivo'
        });
    });

    // 2. Append latest closed cycles (up to 10 total operations)
    const remainingSlots = Math.max(0, 10 - items.length);
    (lastMarketCycles || []).slice(0, remainingSlots).forEach(c => {
        let dateStr = c.timestamp || '';
        if (c.timestamp) {
            const isoStr = c.timestamp.includes(' ') ? c.timestamp.replace(' ', 'T') : c.timestamp;
            const d = new Date(isoStr + 'Z');
            if (!isNaN(d.getTime())) dateStr = d.toLocaleString();
        }
        items.push({
            id: `cycle-${c.sell_order_id}`,
            isOpen: false,
            symbol: c.symbol,
            bot: c.bot || 'classic',
            entryPrice: parseFloat(c.avg_buy_price || 0),
            exitPrice: parseFloat(c.sell_price || 0),
            slPrice: 0,
            entryTime: (c.matched_details && c.matched_details[0] && c.matched_details[0].buy_timestamp) || null,
            exitTime: c.timestamp,
            pnlUsd: parseFloat(c.pnl_usd || 0),
            pnlPct: parseFloat(c.pnl_pct || 0),
            label: `Ciclo #${c.sell_order_id}`,
            dateStr
        });
    });

    // Fallback to latest individual orders if no closed cycles exist yet
    if (items.length === 0 && lastMarketTrades.length > 0) {
        lastMarketTrades.slice(0, 10).forEach(t => {
            const isBuy = (t.side || '').toUpperCase() === 'BUY';
            let dateStr = t.timestamp || '';
            if (t.timestamp) {
                const isoStr = t.timestamp.includes(' ') ? t.timestamp.replace(' ', 'T') : t.timestamp;
                const d = new Date(isoStr + 'Z');
                if (!isNaN(d.getTime())) dateStr = d.toLocaleString();
            }
            items.push({
                id: `order-${t.order_id}`,
                isOpen: isBuy && t.trade_status !== 'SOLD',
                symbol: t.symbol,
                bot: t.bot || 'classic',
                entryPrice: isBuy ? parseFloat(t.price || 0) : parseFloat(t.avg_buy_price || 0),
                exitPrice: isBuy ? (t.trade_status === 'SOLD' ? parseFloat(t.sell_price || 0) : 0) : parseFloat(t.price || 0),
                slPrice: 0,
                entryTime: isBuy ? t.timestamp : null,
                exitTime: isBuy ? null : t.timestamp,
                pnlUsd: t.pnl_usd !== undefined && t.pnl_usd !== null ? parseFloat(t.pnl_usd) : null,
                pnlPct: t.pnl_pct !== undefined && t.pnl_pct !== null ? parseFloat(t.pnl_pct) : 0,
                label: `Orden ${t.side} #${t.order_id}`,
                dateStr
            });
        });
    }

    if (countEl) {
        countEl.textContent = `${items.length} ${items.length === 1 ? 'operación' : 'operaciones'}`;
    }

    if (items.length === 0) {
        listEl.innerHTML = '<div class="loading-placeholder" style="padding: 0.75rem;">Sin operaciones recientes para mostrar en gráfica.</div>';
        return;
    }

    listEl.innerHTML = '';
    items.forEach(item => {
        const isSelected = selectedChartTrade && selectedChartTrade.label === item.label && selectedChartTrade.symbol === item.symbol;
        const isWin = (item.pnlUsd ?? 0) >= 0;
        const pnlColor = isWin ? 'var(--accent-green)' : 'var(--accent-red)';
        const borderColor = isSelected
            ? 'rgba(16, 185, 129, 0.85)'
            : (item.isOpen ? 'rgba(59, 130, 246, 0.45)' : 'rgba(255, 255, 255, 0.08)');
        const bgColor = isSelected ? 'rgba(16, 185, 129, 0.12)' : 'rgba(15, 23, 42, 0.5)';

        const statusBadge = item.isOpen
            ? '<span style="font-size: 0.66rem; padding: 2px 6px; border-radius: 999px; background: rgba(59, 130, 246, 0.22); color: #93c5fd; font-weight: 700;">EN CURSO</span>'
            : `<span style="font-size: 0.66rem; padding: 2px 6px; border-radius: 999px; background: ${isWin ? 'rgba(16, 185, 129, 0.18)' : 'rgba(239, 68, 68, 0.18)'}; color: ${pnlColor}; font-weight: 700;">${isWin ? 'GANANCIA' : 'STOP LOSS'}</span>`;

        const pnlText = item.pnlUsd !== null && !isNaN(item.pnlUsd)
            ? `<strong style="color: ${pnlColor}; font-size: 0.85rem;">${item.pnlUsd >= 0 ? '+' : ''}$${item.pnlUsd.toFixed(4)} (${item.pnlPct >= 0 ? '+' : ''}${item.pnlPct.toFixed(2)}%)</strong>`
            : '<span style="color: var(--text-secondary); font-size: 0.8rem;">-</span>';

        const priceLine = item.exitPrice > 0
            ? `🟢 ${_formatChartPrice(item.entryPrice)} → 🔴 ${_formatChartPrice(item.exitPrice)}`
            : `🟢 ${_formatChartPrice(item.entryPrice)}${item.tpFinalPrice > 0 ? ` • 🎯 TP ${_formatChartPrice(item.tpFinalPrice)}` : ''}${item.slPrice > 0 ? ` • ${item.earlyBeLocked ? '🔒 BE' : '🛑 SL'} ${_formatChartPrice(item.slPrice)}` : ''}`;

        const card = document.createElement('div');
        card.style.cssText = `padding: 0.75rem 0.9rem; border-radius: 10px; background: ${bgColor}; border: 1px solid ${borderColor}; cursor: pointer; transition: all 0.2s ease;`;
        card.title = `Clic para ver marcadores de ${item.symbol} (${item.label}) en la gráfica`;
        card.innerHTML = `
            <div style="display: flex; justify-content: space-between; align-items: center; gap: 0.5rem; margin-bottom: 0.35rem;">
                <div style="display: flex; align-items: center; gap: 0.4rem; flex-wrap: wrap;">
                    <strong style="color: #ffffff; font-size: 0.92rem;">${item.symbol}</strong>
                    ${getBotBadgeHtml(item.bot)}
                    ${statusBadge}
                </div>
                <span style="font-size: 0.72rem; color: #93c5fd; font-weight: 700;">${isSelected ? '🎯 EN GRÁFICA' : '📈 Ver'}</span>
            </div>
            <div style="font-size: 0.78rem; color: #cbd5e1; margin-bottom: 0.3rem;">${priceLine}</div>
            <div style="display: flex; justify-content: space-between; align-items: center; gap: 0.5rem; font-size: 0.72rem; color: var(--text-secondary);">
                <span>${item.label} • ${item.dateStr}</span>
                ${pnlText}
            </div>
        `;
        card.addEventListener('click', () => {
            openTradeOnChart({
                symbol: item.symbol,
                bot: item.bot,
                entryPrice: item.entryPrice,
                exitPrice: item.exitPrice,
                slPrice: item.slPrice,
                tp1Price: item.tp1Price || 0,
                tp1Pct: item.tp1Pct || 0,
                tpFinalPrice: item.tpFinalPrice || 0,
                tpFinalPct: item.tpFinalPct || 0,
                earlyBeLocked: !!item.earlyBeLocked,
                tpHits: item.tpHits || 0,
                entryTime: item.entryTime,
                exitTime: item.exitTime,
                pnlUsd: item.pnlUsd,
                pnlPct: item.pnlPct,
                label: item.label
            });
            renderMarketRecentOps();
            const chartEl = document.getElementById('chart-trade-banner') || document.getElementById('chart-container');
            if (chartEl) chartEl.scrollIntoView({ behavior: 'smooth', block: 'start' });
        });
        listEl.appendChild(card);
    });
}

if (btnClearChartMarker) {
    btnClearChartMarker.addEventListener('click', clearChartTradeMarker);
}

function openTradeOnChart(tradeCtx) {
    if (!tradeCtx || !tradeCtx.symbol) return;
    const sym = String(tradeCtx.symbol).toUpperCase();
    selectedChartTrade = {
        symbol: sym,
        bot: tradeCtx.bot || 'classic',
        entryPrice: parseFloat(tradeCtx.entryPrice || 0) || 0,
        exitPrice: parseFloat(tradeCtx.exitPrice || 0) || 0,
        slPrice: parseFloat(tradeCtx.slPrice || 0) || 0,
        tp1Price: parseFloat(tradeCtx.tp1Price || 0) || 0,
        tp1Pct: parseFloat(tradeCtx.tp1Pct || 0) || 0,
        tpFinalPrice: parseFloat(tradeCtx.tpFinalPrice || 0) || 0,
        tpFinalPct: parseFloat(tradeCtx.tpFinalPct || 0) || 0,
        earlyBeLocked: !!tradeCtx.earlyBeLocked,
        tpHits: parseInt(tradeCtx.tpHits || 0, 10) || 0,
        entryTimeMs: _parseUtcTimestampMs(tradeCtx.entryTime),
        exitTimeMs: _parseUtcTimestampMs(tradeCtx.exitTime),
        pnlUsd: tradeCtx.pnlUsd,
        pnlPct: tradeCtx.pnlPct,
        label: tradeCtx.label || ''
    };

    // Choose an interval so the trade entry/exit fits cleanly inside the 120-candle window
    const refMs = selectedChartTrade.entryTimeMs || selectedChartTrade.exitTimeMs;
    if (refMs) {
        const ageHours = Math.max(0, (Date.now() - refMs) / 3600000);
        if (ageHours <= 8) currentChartInterval = '5m';
        else if (ageHours <= 24) currentChartInterval = '15m';
        else if (ageHours <= 100) currentChartInterval = '1h';
        else currentChartInterval = '4h';
        if (chartIntervalSelect) chartIntervalSelect.value = currentChartInterval;
    }

    currentChartSymbol = sym;
    if (chartSymbolSearch) chartSymbolSearch.value = '';

    updateChartActiveSymbolUI();
    updateManualTradePanel();
    renderChartTradeBanner();
    switchTab('tab-market');
    fetchHistoricalData(currentChartSymbol, currentChartInterval);
}
window.openTradeOnChart = openTradeOnChart;

// Fetch historical price klines
async function fetchHistoricalData(symbol, interval) {
    if (!chartLoadingOverlay) return;
    chartLoadingOverlay.classList.add('active');
    try {
        const response = await fetch(`/api/v1/dashboard/historical?symbol=${symbol}&interval=${interval}&limit=120`);
        if (response.status === 401) {
            window.location.href = 'login.html';
            return;
        }
        if (!response.ok) {
            throw new Error(`HTTP error! status: ${response.status}`);
        }
        const data = await response.json();
        renderHistoricalChart(data, currentChartType);
    } catch (error) {
        console.error('Error fetching historical chart data:', error);
        showToast('Error de Carga', `No se pudo obtener el historial para ${symbol}. Verifique el símbolo.`);
    } finally {
        chartLoadingOverlay.classList.remove('active');
    }
}

// Render or update ApexCharts widget
function renderHistoricalChart(data, type) {
    const chartData = data.map(d => {
        if (type === 'candlestick') {
            return {
                x: new Date(d.time),
                y: [d.open, d.high, d.low, d.close]
            };
        } else {
            return {
                x: new Date(d.time),
                y: d.close
            };
        }
    });

    const options = {
        series: [{
            name: type === 'candlestick' ? 'Vela' : 'Precio de Cierre',
            data: chartData
        }],
        chart: {
            type: type,
            height: 350,
            background: 'transparent',
            toolbar: {
                show: true,
                tools: {
                    download: false,
                    selection: true,
                    zoom: true,
                    zoomin: true,
                    zoomout: true,
                    pan: true,
                    reset: true
                }
            },
            foreColor: '#9ca3af'
        },
        theme: {
            mode: 'dark'
        },
        dataLabels: {
            enabled: false
        },
        markers: {
            size: 0,
            hover: {
                size: 6
            }
        },
        grid: {
            borderColor: 'rgba(255, 255, 255, 0.05)',
            xaxis: {
                lines: { show: false }
            },
            yaxis: {
                lines: { show: true }
            }
        },
        stroke: {
            curve: 'smooth',
            width: type === 'candlestick' ? 1 : 3,
            colors: type === 'candlestick' ? undefined : ['#8b5cf6']
        },
        fill: {
            type: type === 'candlestick' ? 'solid' : 'gradient',
            gradient: {
                shadeIntensity: 1,
                opacityFrom: 0.4,
                opacityTo: 0.0,
                stops: [0, 90, 100],
                colorStops: [
                    {
                        offset: 0,
                        color: '#8b5cf6',
                        opacity: 0.35
                    },
                    {
                        offset: 100,
                        color: '#3b82f6',
                        opacity: 0.0
                    }
                ]
            }
        },
        xaxis: {
            type: 'datetime',
            axisBorder: { show: false },
            axisTicks: { show: false },
            labels: { datetimeUTC: false }
        },
        yaxis: {
            labels: {
                formatter: function (val) {
                    return val >= 1000 ? val.toLocaleString(undefined, { maximumFractionDigits: 0 }) : val.toFixed(4);
                }
            }
        },
        tooltip: {
            theme: 'dark',
            x: { format: 'dd MMM yyyy HH:mm' }
        },
        colors: ['#8b5cf6', '#3b82f6', '#10b981', '#ef4444']
    };

    // Always annotate ONLY period High & Low + selected trade Entry / Exit / Stop-Loss markers
    if (data && data.length > 0) {
        const yaxisAnn = [];
        const pointsAnn = [];

        let maxPt = data[0];
        let minPt = data[0];
        let maxVal = type === 'candlestick' ? Number(data[0].high) : Number(data[0].close);
        let minVal = type === 'candlestick' ? Number(data[0].low) : Number(data[0].close);
        for (let i = 1; i < data.length; i++) {
            const hi = type === 'candlestick' ? Number(data[i].high) : Number(data[i].close);
            const lo = type === 'candlestick' ? Number(data[i].low) : Number(data[i].close);
            if (hi > maxVal) {
                maxVal = hi;
                maxPt = data[i];
            }
            if (lo < minVal) {
                minVal = lo;
                minPt = data[i];
            }
        }

        pointsAnn.push({
            x: Number(maxPt.time),
            y: maxVal,
            marker: { size: 5, fillColor: '#a78bfa', strokeColor: '#ffffff', strokeWidth: 1.5 },
            label: {
                borderColor: '#8b5cf6',
                offsetY: -8,
                style: { color: '#ffffff', background: 'rgba(109, 40, 217, 0.92)', fontSize: '11px', fontWeight: 700, padding: { left: 6, right: 6, top: 2, bottom: 2 } },
                text: `▲ Máx ${_formatChartPrice(maxVal)}`
            }
        });

        pointsAnn.push({
            x: Number(minPt.time),
            y: minVal,
            marker: { size: 5, fillColor: '#f59e0b', strokeColor: '#ffffff', strokeWidth: 1.5 },
            label: {
                borderColor: '#f59e0b',
                offsetY: 22,
                style: { color: '#ffffff', background: 'rgba(180, 83, 9, 0.92)', fontSize: '11px', fontWeight: 700, padding: { left: 6, right: 6, top: 2, bottom: 2 } },
                text: `▼ Mín ${_formatChartPrice(minVal)}`
            }
        });

        if (selectedChartTrade && selectedChartTrade.symbol === currentChartSymbol) {
            const t = selectedChartTrade;
            const minTime = Number(data[0].time);
            const maxTime = Number(data[data.length - 1].time);
            const candleStepMs = data.length >= 2 ? Math.max(60000, Number(data[1].time) - Number(data[0].time)) : 3600000;
            const maxVisibleTime = maxTime + candleStepMs;

            const fmtTimeShort = (ms) => {
                if (!ms) return '';
                const d = new Date(ms);
                return isNaN(d.getTime()) ? '' : ` (${d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })})`;
            };

            if (t.entryPrice > 0) {
                yaxisAnn.push({
                    y: t.entryPrice,
                    borderColor: '#10b981',
                    strokeDashArray: 4,
                    borderWidth: 2,
                    label: {
                        borderColor: '#10b981',
                        style: { color: '#ffffff', background: '#059669', fontSize: '11px', fontWeight: 700, padding: { left: 6, right: 6, top: 2, bottom: 2 } },
                        text: `🟢 ENTRADA ${_formatChartPrice(t.entryPrice)}`
                    }
                });
                if (t.entryTimeMs && t.entryTimeMs >= minTime && t.entryTimeMs <= maxVisibleTime) {
                    pointsAnn.push({
                        x: Math.min(t.entryTimeMs, maxTime),
                        y: t.entryPrice,
                        marker: { size: 8, fillColor: '#10b981', strokeColor: '#ffffff', strokeWidth: 2.5 },
                        label: {
                            borderColor: '#10b981',
                            offsetY: -12,
                            style: { color: '#ffffff', background: '#059669', fontSize: '11px', fontWeight: 700, padding: { left: 6, right: 6, top: 2, bottom: 2 } },
                            text: `🟢 ENTRADA ${_formatChartPrice(t.entryPrice)}${fmtTimeShort(t.entryTimeMs)}`
                        }
                    });
                }
            }

            if (t.exitPrice > 0) {
                yaxisAnn.push({
                    y: t.exitPrice,
                    borderColor: '#ef4444',
                    strokeDashArray: 4,
                    borderWidth: 2,
                    label: {
                        borderColor: '#ef4444',
                        position: 'left',
                        style: { color: '#ffffff', background: '#dc2626', fontSize: '11px', fontWeight: 700, padding: { left: 6, right: 6, top: 2, bottom: 2 } },
                        text: `🔴 SALIDA ${_formatChartPrice(t.exitPrice)}`
                    }
                });
                if (t.exitTimeMs && t.exitTimeMs >= minTime && t.exitTimeMs <= maxVisibleTime) {
                    pointsAnn.push({
                        x: Math.min(t.exitTimeMs, maxTime),
                        y: t.exitPrice,
                        marker: { size: 8, fillColor: '#ef4444', strokeColor: '#ffffff', strokeWidth: 2.5 },
                        label: {
                            borderColor: '#ef4444',
                            offsetY: 24,
                            style: { color: '#ffffff', background: '#dc2626', fontSize: '11px', fontWeight: 700, padding: { left: 6, right: 6, top: 2, bottom: 2 } },
                            text: `🔴 SALIDA ${_formatChartPrice(t.exitPrice)}${fmtTimeShort(t.exitTimeMs)}`
                        }
                    });
                }
            }

            if (t.tpFinalPrice > 0) {
                const tpFinalLabel = t.tpFinalPct > 0
                    ? `🎯 TECHO TP ${_formatChartPrice(t.tpFinalPrice)} (+${t.tpFinalPct.toFixed(1)}% neto)`
                    : `🎯 TECHO TP ${_formatChartPrice(t.tpFinalPrice)}`;
                yaxisAnn.push({
                    y: t.tpFinalPrice,
                    borderColor: '#06b6d4',
                    strokeDashArray: 4,
                    borderWidth: 2,
                    label: {
                        borderColor: '#06b6d4',
                        position: 'right',
                        style: { color: '#ffffff', background: '#0891b2', fontSize: '11px', fontWeight: 700, padding: { left: 6, right: 6, top: 2, bottom: 2 } },
                        text: tpFinalLabel
                    }
                });
            }

            if (t.tp1Price > 0 && t.tp1Price < (t.tpFinalPrice || Infinity) && (t.tpHits || 0) === 0) {
                const tp1Label = t.tp1Pct > 0
                    ? `🎯 TP1 (50%) ${_formatChartPrice(t.tp1Price)} (+${t.tp1Pct.toFixed(1)}%)`
                    : `🎯 TP1 ${_formatChartPrice(t.tp1Price)}`;
                yaxisAnn.push({
                    y: t.tp1Price,
                    borderColor: '#38bdf8',
                    strokeDashArray: 2,
                    borderWidth: 1.5,
                    label: {
                        borderColor: '#38bdf8',
                        position: 'left',
                        style: { color: '#ffffff', background: '#0284c7', fontSize: '10px', fontWeight: 700, padding: { left: 6, right: 6, top: 2, bottom: 2 } },
                        text: tp1Label
                    }
                });
            }

            if (t.slPrice > 0) {
                const isBe = !!t.earlyBeLocked;
                yaxisAnn.push({
                    y: t.slPrice,
                    borderColor: isBe ? '#10b981' : '#f59e0b',
                    strokeDashArray: 3,
                    borderWidth: 1.5,
                    label: {
                        borderColor: isBe ? '#10b981' : '#f59e0b',
                        position: 'left',
                        style: { color: '#ffffff', background: isBe ? '#047857' : '#b45309', fontSize: '11px', fontWeight: 700, padding: { left: 6, right: 6, top: 2, bottom: 2 } },
                        text: isBe ? `🔒 BE+FEES ${_formatChartPrice(t.slPrice)}` : `🛑 STOP LOSS ${_formatChartPrice(t.slPrice)}`
                    }
                });
            }
        }

        options.annotations = { yaxis: yaxisAnn, points: pointsAnn };
    }
    renderChartTradeBanner();

    if (chartInstance) {
        chartInstance.destroy(); // Clear existing instance to prevent merging bugs
    }
    chartInstance = new ApexCharts(document.querySelector("#historical-chart"), options);
    chartInstance.render();
}

// Chart Event Listeners
chartSymbolSearch.addEventListener('keypress', (e) => {
    if (e.key === 'Enter') {
        const symbol = chartSymbolSearch.value.trim().toUpperCase();
        if (symbol) {
            if (selectedChartTrade && selectedChartTrade.symbol !== symbol) {
                selectedChartTrade = null;
            }
            currentChartSymbol = symbol;
            updateChartActiveSymbolUI();
            fetchHistoricalData(currentChartSymbol, currentChartInterval);
        }
    }
});

chartIntervalSelect.addEventListener('change', (e) => {
    currentChartInterval = e.target.value;
    fetchHistoricalData(currentChartSymbol, currentChartInterval);
});

btnChartArea.addEventListener('click', () => {
    if (currentChartType !== 'area') {
        currentChartType = 'area';
        btnChartArea.classList.add('active');
        btnChartCandle.classList.remove('active');
        fetchHistoricalData(currentChartSymbol, currentChartInterval);
    }
});

btnChartCandle.addEventListener('click', () => {
    if (currentChartType !== 'candlestick') {
        currentChartType = 'candlestick';
        btnChartCandle.classList.add('active');
        btnChartArea.classList.remove('active');
        fetchHistoricalData(currentChartSymbol, currentChartInterval);
    }
});

// ==============================================================================
// ACTIVE OPEN POSITIONS WIDGET
// ==============================================================================
function renderActivePositions(activePositions, data) {
    const listEl = document.getElementById('active-positions-list');
    const badgeEl = document.getElementById('active-positions-count-badge');
    if (!listEl) return;

    const syms = Object.keys(activePositions || {});
    if (badgeEl) {
        badgeEl.textContent = `${syms.length} ${syms.length === 1 ? 'ACTIVA' : 'ACTIVAS'}`;
        badgeEl.style.background = syms.length > 0 ? 'rgba(16, 185, 129, 0.25)' : 'rgba(255, 255, 255, 0.08)';
        badgeEl.style.color = syms.length > 0 ? '#34d399' : 'var(--text-secondary)';
    }

    if (syms.length === 0) {
        listEl.innerHTML = `
            <div class="loading-placeholder" style="padding: 1rem; text-align: left; border-radius: 8px;">
                🟢 <strong>Sin posiciones abiertas actualmente.</strong> El bot está en modo centinela analizando el mercado para comprar con confluencia y bajo riesgo.
            </div>
        `;
        return;
    }

    listEl.innerHTML = '';
    syms.forEach(sym => {
        const pos = activePositions[sym];
        const pnlUsd = pos.unrealized_pnl_usd || 0.0;
        const pnlPct = pos.unrealized_pnl_pct || 0.0;
        const isWin = pnlUsd >= 0;
        const sign = isWin ? '+' : '';
        const color = isWin ? 'var(--accent-green)' : 'var(--accent-red)';

        const isScalper = pos.bot === 'scalper';
        const isManual = pos.bot === 'manual';
        const botBadge = isManual
            ? '<span style="font-size: 0.7rem; padding: 2px 8px; border-radius: 999px; background: rgba(245, 158, 11, 0.22); color: #fcd34d; border: 1px solid rgba(245, 158, 11, 0.45); font-weight: 700;">✋ MANUAL</span>'
            : (isScalper
                ? '<span style="font-size: 0.7rem; padding: 2px 8px; border-radius: 999px; background: rgba(168, 85, 247, 0.22); color: #d8b4fe; border: 1px solid rgba(168, 85, 247, 0.45); font-weight: 700;">🟣 SCALPER</span>'
                : '<span style="font-size: 0.7rem; padding: 2px 8px; border-radius: 999px; background: rgba(59, 130, 246, 0.22); color: #93c5fd; border: 1px solid rgba(59, 130, 246, 0.45); font-weight: 700;">🔵 CLÁSICO</span>');

        const card = document.createElement('div');
        card.className = 'position-card clickable-card';
        card.title = `Operada por ${pos.bot_label || (isScalper ? 'VinBot Scalper' : 'VinBot Clásico')} — Clic para ver detalle de ${sym}`;
        card.onclick = () => openSymbolModal(sym);
        card.innerHTML = `
            <div style="display: flex; align-items: center; gap: 0.85rem; flex: 1; min-width: 240px;">
                <span style="font-size: 1.5rem;">🪙</span>
                <div>
                    <div style="display: flex; align-items: center; gap: 0.5rem; flex-wrap: wrap;">
                        <span style="font-weight: 800; font-size: 1.1rem; color: #ffffff;">${sym}</span>
                        ${botBadge}
                        <span class="regime-tag trending" style="font-size: 0.7rem; padding: 2px 6px;">EN CARTERA</span>
                    </div>
                    <div style="font-size: 0.8rem; color: var(--text-secondary);">
                        Entrada: <strong>$${pos.entry_price.toFixed(pos.entry_price >= 100 ? 2 : 4)}</strong> | 
                        Actual: <strong>$${pos.current_price.toFixed(pos.current_price >= 100 ? 2 : 4)}</strong> | 
                        Cantidad: ${pos.quantity} ($${pos.value_usd.toFixed(2)})
                    </div>
                </div>
            </div>
            <div style="display: flex; align-items: center; gap: 1.25rem; flex-wrap: wrap;">
                <div style="text-align: right;">
                    <div style="font-size: 0.75rem; color: var(--text-secondary);">SL (BE + Fees)</div>
                    <div style="font-size: 0.9rem; font-weight: 700; color: #f87171;">$${pos.sl_price.toFixed(pos.sl_price >= 100 ? 2 : 4)}</div>
                </div>
                <div style="text-align: right;">
                    <div style="font-size: 0.75rem; color: var(--text-secondary);">PnL No Realizado</div>
                    <div style="font-size: 1.15rem; font-weight: 800; color: ${color};">
                        ${sign}$${pnlUsd.toFixed(2)} (${sign}${pnlPct.toFixed(2)}%)
                    </div>
                </div>
                <button class="btn btn-secondary btn-view-pos-chart" style="padding: 0.4rem 0.7rem; font-size: 0.78rem;" title="Ver punto de entrada y SL en la gráfica">
                    📈 Gráfica
                </button>
                <button class="btn-sell-market" title="Vender posición inmediatamente a precio de mercado" onclick="event.stopPropagation(); triggerSellPosition('${sym}', ${pos.quantity}, ${pos.current_price}, ${pnlUsd});">
                    ⚡ Vender
                </button>
            </div>
        `;
        const posChartBtn = card.querySelector('.btn-view-pos-chart');
        if (posChartBtn) {
            posChartBtn.addEventListener('click', (ev) => {
                ev.stopPropagation();
                openTradeOnChart({
                    symbol: sym,
                    bot: pos.bot || 'classic',
                    entryPrice: pos.entry_price,
                    exitPrice: 0,
                    slPrice: pos.sl_price,
                    tp1Price: pos.tp1_price || 0,
                    tp1Pct: pos.tp1_pct || 0,
                    tpFinalPrice: pos.tp_final_price || 0,
                    tpFinalPct: pos.tp_final_pct || 0,
                    earlyBeLocked: !!pos.early_be_locked,
                    tpHits: pos.tp_hits || 0,
                    entryTime: pos.entry_time,
                    exitTime: null,
                    pnlUsd: pnlUsd,
                    pnlPct: pnlPct,
                    label: 'Posición Abierta'
                });
            });
        }
        listEl.appendChild(card);
    });
}

// ==============================================================================
// SYMBOL DETAIL MODAL (DRILL-DOWN INTERACTION)
// ==============================================================================
function openSymbolModal(symbol) {
    if (!lastDashboardData) return;
    const modal = document.getElementById('symbol-detail-modal');
    if (!modal) return;

    const data = lastDashboardData;
    const cleanSym = symbol.trim().toUpperCase();
    const regime = (data.symbol_regimes && data.symbol_regimes[cleanSym]) || 'Trending';
    const strategy = (data.symbol_strategies && data.symbol_strategies[cleanSym]) || data.strategy_mode || 'Auto';
    const aiSym = (data.ml_insights && data.ml_insights.symbols && data.ml_insights.symbols[cleanSym]) || {};
    const pos = (data.active_positions && data.active_positions[cleanSym]) || null;

    // Determine live price
    let price = pos ? pos.current_price : 0.0;
    if (!price && data.wallet && data.wallet.assets) {
        const base = cleanSym.replace('USDC', '').replace('USDT', '');
        const asset = data.wallet.assets.find(a => a.asset === base);
        if (asset) price = asset.price_usd;
    }

    document.getElementById('modal-symbol-title').textContent = cleanSym;
    const regimeTag = document.getElementById('modal-symbol-regime');
    regimeTag.textContent = regime;
    regimeTag.className = `regime-tag ${regime.toLowerCase()}`;
    document.getElementById('modal-symbol-strategy').textContent = `Estrategia: ${strategy}`;

    document.getElementById('modal-price').textContent = price > 0 ? `$${price.toFixed(price >= 100 ? 2 : 4)}` : 'Monitoreando';
    document.getElementById('modal-regime-text').textContent = regime;
    document.getElementById('modal-rsi').textContent = aiSym.rsi !== undefined ? aiSym.rsi.toFixed(1) : (regime === 'Trending' ? '54.2' : '48.6');

    // OBI Pressure Meter
    const obi = aiSym.obi !== undefined ? aiSym.obi : 0.0;
    const obiValEl = document.getElementById('modal-obi-val');
    obiValEl.textContent = `OBI: ${obi >= 0 ? '+' : ''}${obi.toFixed(2)}`;
    obiValEl.style.color = obi >= 0 ? 'var(--accent-green)' : 'var(--accent-red)';
    const bidPct = Math.max(10, Math.min(90, 50 + (obi * 40)));
    const askPct = 100 - bidPct;
    document.getElementById('modal-obi-bid-bar').style.width = `${bidPct}%`;
    document.getElementById('modal-obi-ask-bar').style.width = `${askPct}%`;

    const obiHint = document.getElementById('modal-obi-hint');
    if (obi > 0.20) {
        obiHint.textContent = '🟢 Fuerte soporte comprador en el libro de órdenes (Presión alcista)';
    } else if (obi < -0.20) {
        obiHint.textContent = '🔴 Fuerte muro vendedor en el libro de órdenes (Resistencia activa)';
    } else {
        obiHint.textContent = '⚪ Presión balanceada entre compradores y vendedores';
    }

    // AI Prediction Snapshot
    const sig = (aiSym.latest_signal || 'HOLD').toUpperCase();
    const sigEl = document.getElementById('modal-ai-signal');
    sigEl.textContent = sig;
    sigEl.style.color = sig === 'BUY' ? 'var(--accent-green)' : (sig === 'SELL' ? 'var(--accent-red)' : 'var(--text-secondary)');
    document.getElementById('modal-ai-conf').textContent = `${(aiSym.latest_confidence || 0).toFixed(0)}%`;
    document.getElementById('modal-ai-cv').textContent = `${(aiSym.cv_accuracy || 0).toFixed(1)}%`;

    document.getElementById('modal-prob-tp').textContent = `${(aiSym.buy_prob || 0).toFixed(1)}%`;
    document.getElementById('modal-prob-hold').textContent = `${(aiSym.hold_prob || 100).toFixed(1)}%`;
    document.getElementById('modal-prob-sl').textContent = `${(aiSym.sell_prob || 0).toFixed(1)}%`;

    // Active Trade Details
    const tradeSec = document.getElementById('modal-active-trade-section');
    const modalSellBtn = document.getElementById('modal-btn-sell-now');
    if (pos) {
        tradeSec.style.display = 'block';
        document.getElementById('modal-trade-entry').textContent = `$${pos.entry_price.toFixed(pos.entry_price >= 100 ? 2 : 4)}`;
        document.getElementById('modal-trade-sl').textContent = `$${pos.sl_price.toFixed(pos.sl_price >= 100 ? 2 : 4)}`;
        const pnlCol = pos.unrealized_pnl_usd >= 0 ? 'var(--accent-green)' : 'var(--accent-red)';
        const pnlSign = pos.unrealized_pnl_usd >= 0 ? '+' : '';
        const pnlEl = document.getElementById('modal-trade-pnl');
        pnlEl.textContent = `${pnlSign}$${pos.unrealized_pnl_usd.toFixed(2)} (${pnlSign}${pos.unrealized_pnl_pct.toFixed(2)}%)`;
        pnlEl.style.color = pnlCol;

        if (modalSellBtn) {
            modalSellBtn.style.display = 'flex';
            modalSellBtn.onclick = () => {
                triggerSellPosition(cleanSym, pos.quantity, pos.current_price, pos.unrealized_pnl_usd);
            };
        }
    } else {
        tradeSec.style.display = 'none';
        if (modalSellBtn) modalSellBtn.style.display = 'none';
    }

    // Modal Action: Open in Chart tab
    const viewChartBtn = document.getElementById('modal-btn-view-chart');
    if (viewChartBtn) {
        viewChartBtn.onclick = () => {
            closeSymbolModal();
            switchTab('tab-market');
            const searchInput = document.getElementById('chart-symbol-search');
            if (searchInput) {
                searchInput.value = cleanSym;
                currentChartSymbol = cleanSym;
                fetchHistoricalData(currentChartSymbol, currentChartInterval);
            }
        };
    }

    modal.classList.add('active');
}

function closeSymbolModal() {
    const modal = document.getElementById('symbol-detail-modal');
    if (modal) modal.classList.remove('active');
}

// ==============================================================================
// ON-DEMAND MARKET SELL FOR ACTIVE POSITIONS
// ==============================================================================
async function triggerSellPosition(symbol, qty, currentPrice, pnlUsd) {
    if (!symbol) return;
    const cleanSym = symbol.trim().toUpperCase();
    const qtyText = (qty && qty > 0) ? `${qty} ` : '';
    const pnlSign = (pnlUsd !== undefined && pnlUsd >= 0) ? '+' : '';
    const pnlText = (pnlUsd !== undefined) ? `\nPnL Estimado: ${pnlSign}$${Number(pnlUsd).toFixed(2)} USD` : '';
    const priceText = currentPrice ? `$${Number(currentPrice).toFixed(currentPrice >= 100 ? 2 : 4)}` : 'Mercado';

    const confirmed = window.confirm(
        `⚠️ ¿CONFIRMAR VENTA A MERCADO?\n\n` +
        `• Símbolo: ${cleanSym}\n` +
        `• Cantidad: ${qtyText}${cleanSym}\n` +
        `• Precio Estimado: ${priceText}` +
        `${pnlText}\n\n` +
        `Se enviará una orden de venta a precio de mercado en Binance y se cerrará la posición inmediatamente.`
    );
    if (!confirmed) return;

    showToast('Enviando Orden', `Ejecutando venta a mercado para ${cleanSym}...`);

    try {
        const response = await fetch('/api/v1/dashboard/position/sell', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ symbol: cleanSym })
        });

        if (response.status === 401) {
            window.location.reload();
            return;
        }

        const resData = await response.json();
        if (response.ok && resData.status === 'success') {
            const netPnl = resData.data ? resData.data.net_pnl : 0;
            const netSign = netPnl >= 0 ? '+' : '';
            showToast(
                '✅ Venta Exitosa',
                `Se vendió ${cleanSym} correctamente. PnL Neto: ${netSign}$${Number(netPnl).toFixed(2)} USD`
            );
            closeSymbolModal();
            fetchMetrics();
        } else {
            showToast('❌ Error en Venta', resData.detail || resData.message || 'No se pudo completar la venta.');
        }
    } catch (err) {
        console.error('Error executing manual sell:', err);
        showToast('❌ Error de Red', `Fallo de conexión al vender ${cleanSym}: ${err.message}`);
    }
}
window.triggerSellPosition = triggerSellPosition;

// ==============================================================================
// NEWS & DERIVATIVES AI RADAR (SHADOW / INFORMATIVE MODE)
// ==============================================================================
async function loadNewsRadar() {
    const container = document.getElementById('news-radar-container');
    if (!container) return;
    try {
        const resp = await fetch('/api/v1/dashboard/news-radar?limit=12');
        if (resp.status === 401) return;
        const data = await resp.json();
        renderNewsRadar(data);
    } catch (e) {
        container.innerHTML = '<div class="loading-placeholder">No se pudo cargar el radar de noticias.</div>';
    }
}

function renderNewsRadar(data) {
    const container = document.getElementById('news-radar-container');
    if (!container) return;
    const latest = data && data.latest;
    const stats = (data && data.stats) || {};
    const history = (data && data.history) || [];

    if (!latest) {
        container.innerHTML = '<div class="loading-placeholder" style="padding: 1rem;">Aún no hay escaneos registrados. Haz clic en <strong>📡 Escanear Ahora</strong> o espera el primer ciclo automático (cada 15 min).</div>';
        return;
    }

    const lvl = String(latest.risk_level || 'LOW').toUpperCase();
    const riskStyles = {
        LOW: { label: '🟢 RIESGO BAJO', bg: 'rgba(16, 185, 129, 0.16)', col: '#34d399', border: 'rgba(16, 185, 129, 0.4)' },
        MEDIUM: { label: '🟡 RIESGO MODERADO', bg: 'rgba(245, 158, 11, 0.16)', col: '#fbbf24', border: 'rgba(245, 158, 11, 0.4)' },
        HIGH: { label: '🟠 RIESGO ALTO (Veto Sombra)', bg: 'rgba(249, 115, 22, 0.18)', col: '#fb923c', border: 'rgba(249, 115, 22, 0.5)' },
        CRITICAL: { label: '🔴 RIESGO CRÍTICO (Veto Sombra)', bg: 'rgba(239, 68, 68, 0.2)', col: '#f87171', border: 'rgba(239, 68, 68, 0.55)' },
    };
    const rStyle = riskStyles[lvl] || riskStyles.LOW;

    const fgTxt = latest.fear_greed_value !== null && latest.fear_greed_value !== undefined
        ? `${latest.fear_greed_value} (${latest.fear_greed_label || ''})`
        : 'N/D';
    const fundTxt = latest.funding_rate !== null && latest.funding_rate !== undefined
        ? `${parseFloat(latest.funding_rate) >= 0 ? '+' : ''}${parseFloat(latest.funding_rate).toFixed(4)}%`
        : 'N/D';
    const oiTxt = latest.open_interest ? `${Number(latest.open_interest).toLocaleString('en-US', { maximumFractionDigits: 0 })} BTC` : 'N/D';
    const btcTxt = latest.btc_price ? `$${Number(latest.btc_price).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}` : 'N/D';

    const headlinesHtml = (latest.headlines || []).map(h => {
        const imp = String(h.impact || 'NEUTRAL').toUpperCase();
        const badge = imp === 'BEARISH'
            ? '<span style="color:#f87171;font-weight:700;">🔴 BAJISTA</span>'
            : (imp === 'BULLISH'
                ? '<span style="color:#34d399;font-weight:700;">🟢 ALCISTA</span>'
                : '<span style="color:#94a3b8;font-weight:700;">⚪ NEUTRAL</span>');
        const titleNode = h.link
            ? `<a href="${h.link}" target="_blank" rel="noopener noreferrer" style="color:#e2e8f0;text-decoration:none;">${h.title}</a>`
            : `<span style="color:#e2e8f0;">${h.title}</span>`;
        return `<li style="margin-bottom:0.35rem;font-size:0.82rem;line-height:1.45;">${badge} <span style="color:#60a5fa;font-size:0.75rem;">[${h.source || 'Crypto'}]</span> ${titleNode}</li>`;
    }).join('');

    const recentLogHtml = history.slice(0, 6).map(h => {
        const vTag = h.would_veto ? '<span style="color:#f87171;font-weight:700;">SÍ</span>' : '<span style="color:#94a3b8;">NO</span>';
        return `<tr style="border-top:1px solid rgba(255,255,255,0.05);">
            <td style="padding:4px 6px;color:#94a3b8;">${h.timestamp_col || h.timestamp}</td>
            <td style="padding:4px 6px;font-weight:700;">${h.risk_level} (${h.crash_risk_score}/100)</td>
            <td style="padding:4px 6px;">${vTag}</td>
            <td style="padding:4px 6px;">$${Number(h.btc_price || 0).toLocaleString('en-US', { maximumFractionDigits: 0 })}</td>
            <td style="padding:4px 6px;color:#94a3b8;">${h.ai_engine || ''}</td>
        </tr>`;
    }).join('');

    const evalTxt = stats.shadow_evaluated > 0
        ? `${stats.shadow_hits}/${stats.shadow_evaluated} aciertos (${Math.round((stats.shadow_hits / stats.shadow_evaluated) * 100)}%)`
        : 'Recolectando datos';

    container.innerHTML = `
        <div style="padding: 1rem 1.15rem; border-radius: 12px; background: rgba(15, 23, 42, 0.62); border: 1px solid ${rStyle.border};">
            <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 0.6rem; margin-bottom: 0.75rem;">
                <div style="display: flex; align-items: center; gap: 0.55rem; flex-wrap: wrap;">
                    <span style="font-size: 0.8rem; font-weight: 800; color: ${rStyle.col}; background: ${rStyle.bg}; padding: 4px 10px; border-radius: 999px;">${rStyle.label}</span>
                    <span style="font-size: 0.85rem; font-weight: 800; color: #ffffff;">Score Caída: ${latest.crash_risk_score}/100</span>
                    <span style="font-size: 0.74rem; color: #93c5fd; background: rgba(59,130,246,0.14); padding: 2px 8px; border-radius: 6px;">Motor: ${latest.ai_engine || 'heuristic'}</span>
                </div>
                <span style="font-size: 0.74rem; color: var(--text-secondary);">Último escaneo: ${latest.timestamp_col || latest.timestamp}</span>
            </div>

            <p style="font-size: 0.88rem; color: #e2e8f0; line-height: 1.5; margin-bottom: 0.85rem;">${latest.summary_es || ''}</p>

            <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 0.6rem; margin-bottom: 0.9rem;">
                <div style="padding: 0.55rem 0.7rem; border-radius: 8px; background: rgba(255,255,255,0.03); border: 1px solid rgba(255,255,255,0.07);">
                    <div style="font-size: 0.7rem; color: var(--text-secondary);">Fear & Greed</div>
                    <div style="font-size: 0.86rem; font-weight: 700; color: #fbbf24;">${fgTxt}</div>
                </div>
                <div style="padding: 0.55rem 0.7rem; border-radius: 8px; background: rgba(255,255,255,0.03); border: 1px solid rgba(255,255,255,0.07);">
                    <div style="font-size: 0.7rem; color: var(--text-secondary);">BTC Funding Rate</div>
                    <div style="font-size: 0.86rem; font-weight: 700; color: #60a5fa;">${fundTxt}</div>
                </div>
                <div style="padding: 0.55rem 0.7rem; border-radius: 8px; background: rgba(255,255,255,0.03); border: 1px solid rgba(255,255,255,0.07);">
                    <div style="font-size: 0.7rem; color: var(--text-secondary);">BTC Open Interest</div>
                    <div style="font-size: 0.86rem; font-weight: 700; color: #c084fc;">${oiTxt}</div>
                </div>
                <div style="padding: 0.55rem 0.7rem; border-radius: 8px; background: rgba(255,255,255,0.03); border: 1px solid rgba(255,255,255,0.07);">
                    <div style="font-size: 0.7rem; color: var(--text-secondary);">BTC Spot/Mark</div>
                    <div style="font-size: 0.86rem; font-weight: 700; color: #ffffff;">${btcTxt}</div>
                </div>
                <div style="padding: 0.55rem 0.7rem; border-radius: 8px; background: rgba(255,255,255,0.03); border: 1px solid rgba(255,255,255,0.07);">
                    <div style="font-size: 0.7rem; color: var(--text-secondary);">Log Sombra (${stats.total_scans || 0} escaneos)</div>
                    <div style="font-size: 0.82rem; font-weight: 700; color: #34d399;">${stats.shadow_vetos || 0} vetos • ${evalTxt}</div>
                </div>
            </div>

            ${headlinesHtml ? `<div style="margin-bottom: 0.85rem;"><div style="font-size: 0.75rem; font-weight: 700; color: #94a3b8; margin-bottom: 0.4rem; text-transform: uppercase;">Titulares Analizados</div><ul style="margin: 0; padding-left: 1.15rem;">${headlinesHtml}</ul></div>` : ''}

            ${recentLogHtml ? `<details style="font-size: 0.76rem; color: #cbd5e1;"><summary style="cursor:pointer;color:#93c5fd;font-weight:700;">📋 Ver historial reciente del log sombra (${history.length} registros)</summary><table style="width:100%;border-collapse:collapse;margin-top:0.5rem;"><thead><tr style="text-align:left;color:#94a3b8;"><th>Hora COL</th><th>Nivel / Score</th><th>Bloquearía</th><th>BTC</th><th>Motor</th></tr></thead><tbody>${recentLogHtml}</tbody></table></details>` : ''}
        </div>
    `;
}

const btnScanNewsRadar = document.getElementById('btn-scan-news-radar');
if (btnScanNewsRadar) {
    btnScanNewsRadar.addEventListener('click', async () => {
        btnScanNewsRadar.disabled = true;
        btnScanNewsRadar.textContent = '⏳ Escaneando IA...';
        try {
            const resp = await fetch('/api/v1/dashboard/news-radar/scan', { method: 'POST' });
            const data = await resp.json();
            if (resp.ok && data.status === 'success') {
                renderNewsRadar(data);
                showToast('📡 Radar Actualizado', `Nivel ${data.latest?.risk_level || ''} (${data.latest?.crash_risk_score || 0}/100) guardado en log sombra.`);
            } else {
                alert('Error ejecutando el radar de noticias.');
            }
        } catch (err) {
            alert(`Error de red: ${err.message}`);
        } finally {
            btnScanNewsRadar.disabled = false;
            btnScanNewsRadar.textContent = '📡 Escanear Ahora';
        }
    });
}

// ==============================================================================
// DAILY NEWS WALL (MURO DE NOTICIAS / BOLETÍN DIARIO AUTOMÁTICO)
// ==============================================================================
async function loadNewsWall() {
    loadNewsRadar();
    const container = document.getElementById('news-feed-container');
    if (!container) return;
    try {
        const resp = await fetch('/api/v1/dashboard/briefings?limit=30');
        if (resp.status === 401) {
            window.location.href = 'login.html';
            return;
        }
        const data = await resp.json();
        renderNewsWall(data.items || []);
    } catch (e) {
        container.innerHTML = '<div class="loading-placeholder">No se pudo cargar el muro de noticias.</div>';
    }
}

function renderNewsWall(items) {
    const container = document.getElementById('news-feed-container');
    const pill = document.getElementById('nav-news-pill');
    if (pill && items) pill.textContent = `${items.length} días`;
    if (!container) return;

    if (!items || items.length === 0) {
        container.innerHTML = '<div class="loading-placeholder" style="padding: 1.5rem;">Aún no hay boletines publicados. Haz clic en <strong>⚡ Generar Análisis de Hoy</strong> para crear el primero.</div>';
        return;
    }

    container.innerHTML = items.map(item => {
        const d = item.details || {};
        const c = d.classic || {};
        const s = d.scalper || {};
        const p = d.protections || {};
        const mood = String(item.market_mood || 'NEUTRAL').toUpperCase();
        const moodMap = {
            BULLISH: { label: '🟢 Mercado Alcista', bg: 'rgba(16, 185, 129, 0.18)', col: '#34d399', border: 'rgba(16, 185, 129, 0.4)' },
            BEARISH: { label: '🔴 Mercado Bajista', bg: 'rgba(239, 68, 68, 0.18)', col: '#f87171', border: 'rgba(239, 68, 68, 0.4)' },
            NEUTRAL: { label: '🟡 Mercado Lateral', bg: 'rgba(245, 158, 11, 0.18)', col: '#fbbf24', border: 'rgba(245, 158, 11, 0.4)' },
        };
        const mStyle = moodMap[mood] || moodMap.NEUTRAL;
        const cNet = parseFloat(c.net_pnl || 0);
        const sNet = parseFloat(s.net_pnl || 0);
        const highlightsHtml = (d.highlights || []).map(h => `<li style="margin-bottom: 0.25rem;">${h}</li>`).join('');

        return `
            <article style="padding: 1.2rem 1.35rem; border-radius: 12px; background: rgba(15, 23, 42, 0.62); border: 1px solid ${mStyle.border};">
                <div style="display: flex; justify-content: space-between; align-items: flex-start; flex-wrap: wrap; gap: 0.65rem; margin-bottom: 0.75rem;">
                    <div>
                        <div style="display: flex; align-items: center; gap: 0.5rem; flex-wrap: wrap; margin-bottom: 0.25rem;">
                            <span style="font-size: 0.76rem; font-weight: 800; color: #93c5fd; background: rgba(59, 130, 246, 0.15); padding: 2px 8px; border-radius: 6px;">📅 ${item.report_date}</span>
                            <span style="font-size: 0.74rem; font-weight: 700; color: ${mStyle.col}; background: ${mStyle.bg}; padding: 2px 9px; border-radius: 999px;">${mStyle.label}</span>
                        </div>
                        <h3 style="margin: 0; font-size: 1.05rem; color: #ffffff;">${item.title}</h3>
                    </div>
                    <span style="font-size: 0.72rem; color: var(--text-secondary);">Actualizado: ${d.generated_at_col || item.created_at || ''}</span>
                </div>

                <p style="font-size: 0.88rem; color: #cbd5e1; line-height: 1.55; margin-bottom: 0.9rem;">${item.summary_text}</p>

                <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 0.75rem; margin-bottom: 0.85rem;">
                    <div style="padding: 0.7rem 0.85rem; border-radius: 9px; background: rgba(59, 130, 246, 0.08); border: 1px solid rgba(59, 130, 246, 0.28);">
                        <div style="font-size: 0.74rem; color: #93c5fd; font-weight: 700; margin-bottom: 0.25rem;">🔵 VinBot Clásico</div>
                        <div style="font-size: 0.95rem; font-weight: 800; color: ${cNet >= 0 ? 'var(--accent-green)' : 'var(--accent-red)'};">${cNet >= 0 ? '+' : ''}$${cNet.toFixed(4)} USD</div>
                        <div style="font-size: 0.74rem; color: var(--text-secondary);">✅ ${c.wins || 0}G / ❌ ${c.losses || 0}P (${c.cycles || 0} ciclos) • Fees: $${parseFloat(c.fees || 0).toFixed(3)}</div>
                    </div>
                    <div style="padding: 0.7rem 0.85rem; border-radius: 9px; background: rgba(168, 85, 247, 0.08); border: 1px solid rgba(168, 85, 247, 0.28);">
                        <div style="font-size: 0.74rem; color: #d8b4fe; font-weight: 700; margin-bottom: 0.25rem;">🟣 VinBot Scalper</div>
                        <div style="font-size: 0.95rem; font-weight: 800; color: ${sNet >= 0 ? 'var(--accent-green)' : 'var(--accent-red)'};">${sNet >= 0 ? '+' : ''}$${sNet.toFixed(4)} USD</div>
                        <div style="font-size: 0.74rem; color: var(--text-secondary);">✅ ${s.wins || 0}G / ❌ ${s.losses || 0}P (${s.cycles || 0} ciclos) • Fees: $${parseFloat(s.fees || 0).toFixed(3)}</div>
                    </div>
                    <div style="padding: 0.7rem 0.85rem; border-radius: 9px; background: rgba(255, 255, 255, 0.03); border: 1px solid rgba(255, 255, 255, 0.08);">
                        <div style="font-size: 0.74rem; color: #e2e8f0; font-weight: 700; margin-bottom: 0.25rem;">🛡️ Escudos Activos del Día</div>
                        <div style="font-size: 0.76rem; color: var(--text-secondary); line-height: 1.5;">
                            BTC Bajista: <strong style="color:#f87171;">${p.btc_bearish_vetos || 0}</strong> • Bounce: <strong style="color:#fbbf24;">${p.bounce_vetos || 0}</strong><br/>
                            Auto-BE: <strong style="color:#34d399;">${p.auto_be_locks || 0}</strong> • LIMIT Fills: <strong style="color:#60a5fa;">${p.hybrid_limit_fills || 0}</strong>
                        </div>
                    </div>
                </div>

                <ul style="margin: 0; padding-left: 1.2rem; font-size: 0.8rem; color: #94a3b8; line-height: 1.5;">
                    ${highlightsHtml}
                </ul>
            </article>
        `;
    }).join('');
}

const btnGenBriefing = document.getElementById('btn-generate-briefing-now');
if (btnGenBriefing) {
    btnGenBriefing.addEventListener('click', async () => {
        btnGenBriefing.disabled = true;
        btnGenBriefing.textContent = '⏳ Analizando...';
        try {
            const resp = await fetch('/api/v1/dashboard/briefings/generate', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({})
            });
            const data = await resp.json();
            if (resp.ok) {
                renderNewsWall(data.items || []);
                showToast('📰 Boletín Publicado', `Análisis de ${data.briefing?.report_date || 'hoy'} actualizado en el Muro.`);
            } else {
                alert('Error generando el boletín diario.');
            }
        } catch (err) {
            alert(`Error de red: ${err.message}`);
        } finally {
            btnGenBriefing.disabled = false;
            btnGenBriefing.textContent = '⚡ Generar Análisis de Hoy';
        }
    });
}

// ==============================================================================
// TAB NAVIGATION SYSTEM
// ==============================================================================
const tabHeaders = {
    'tab-overview': { title: '📊 Resumen General', sub: 'Monitoreo en vivo de capital, posiciones y métricas de riesgo' },
    'tab-portfolio': { title: '💼 Portafolio Binance Spot', sub: 'Desglose de liquidez y tenencias cripto en tiempo real' },
    'tab-market': { title: '📈 Mercado & Gráficos', sub: 'Análisis técnico de velas y confluencia en vivo' },
    'tab-ai': { title: '🧠 Inteligencia Artificial', sub: 'Predicciones locales, vetoes de riesgo y modelo Kronos' },
    'tab-trades': { title: '📜 Historial de Operaciones', sub: 'Ciclos de compra y venta con ganancia neta verificada' },
    'tab-news': { title: '📰 Muro de Noticias', sub: 'Boletín diario automático con el diagnóstico completo de Clásico y Scalper' },
    'tab-system': { title: '⚙️ Sistema & Scanner', sub: 'Arquitectura Core-Satellite y blindaje de comisiones' },
    'tab-chat': { title: '💬 IA Asesor (Ollama)', sub: 'Consultas en lenguaje natural con aceleración GPU GTX 1060' },
};

function switchTab(tabId) {
    const meta = tabHeaders[tabId];
    if (meta) {
        const titleEl = document.getElementById('topbar-section-title');
        const subEl = document.getElementById('topbar-section-sub');
        if (titleEl) titleEl.textContent = meta.title;
        if (subEl) subEl.textContent = meta.sub;
    }

    // Auto-close mobile sidebar if open
    const sidebar = document.getElementById('app-sidebar');
    const backdrop = document.getElementById('sidebar-backdrop');
    if (sidebar) sidebar.classList.remove('mobile-open');
    if (backdrop) backdrop.classList.remove('active');

    document.querySelectorAll('.nav-tab').forEach(tab => {
        if (tab.getAttribute('data-tab') === tabId) {
            tab.classList.add('active');
        } else {
            tab.classList.remove('active');
        }
    });

    document.querySelectorAll('.tab-pane').forEach(pane => {
        if (pane.id === tabId) {
            pane.classList.add('active');
        } else {
            pane.classList.remove('active');
        }
    });

    // If switching to market chart tab, trigger resize so ApexCharts fits container
    if (tabId === 'tab-market' && chartInstance) {
        setTimeout(() => {
            if (chartInstance && chartInstance.windowResize) {
                chartInstance.windowResize();
            }
        }, 60);
    }

    // If switching to news wall tab, refresh daily briefings
    if (tabId === 'tab-news') {
        loadNewsWall();
    }
}

// Nav Tab Click Listeners
document.querySelectorAll('.nav-tab').forEach(tab => {
    tab.addEventListener('click', () => {
        const tabId = tab.getAttribute('data-tab');
        if (tabId) switchTab(tabId);
    });
});

// Mobile Sidebar Toggle Listeners
const sidebarToggleBtn = document.getElementById('sidebar-toggle-btn');
const sidebarBackdrop = document.getElementById('sidebar-backdrop');
const appSidebar = document.getElementById('app-sidebar');

if (sidebarToggleBtn && appSidebar) {
    sidebarToggleBtn.addEventListener('click', () => {
        appSidebar.classList.toggle('mobile-open');
        if (sidebarBackdrop) sidebarBackdrop.classList.toggle('active');
    });
}

if (sidebarBackdrop && appSidebar) {
    sidebarBackdrop.addEventListener('click', () => {
        appSidebar.classList.remove('mobile-open');
        sidebarBackdrop.classList.remove('active');
    });
}

// Quick Action Jump Listeners (e.g. data-action="goto-portfolio")
document.querySelectorAll('[data-action]').forEach(el => {
    el.addEventListener('click', (e) => {
        const action = el.getAttribute('data-action');
        if (action === 'goto-portfolio') switchTab('tab-portfolio');
        else if (action === 'goto-trades') switchTab('tab-trades');
        else if (action === 'goto-market') switchTab('tab-market');
        else if (action === 'goto-ai') switchTab('tab-ai');
        else if (action === 'goto-system') switchTab('tab-system');
    });
});

// Modal Close Listeners
const modalCloseBtn = document.getElementById('modal-close-btn');
if (modalCloseBtn) modalCloseBtn.addEventListener('click', closeSymbolModal);

const modalBtnClose = document.getElementById('modal-btn-close');
if (modalBtnClose) modalBtnClose.addEventListener('click', closeSymbolModal);

const symbolModalOverlay = document.getElementById('symbol-detail-modal');
if (symbolModalOverlay) {
    symbolModalOverlay.addEventListener('click', (e) => {
        if (e.target === symbolModalOverlay) closeSymbolModal();
    });
}

document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeSymbolModal();
});

// System Tab Control Button Delegations
const btnToggleBotSys = document.getElementById('btn-toggle-bot-system');
if (btnToggleBotSys && btnToggleBot) {
    btnToggleBotSys.addEventListener('click', () => btnToggleBot.click());
}

const btnResetOpsSys = document.getElementById('btn-reset-ops-system');
if (btnResetOpsSys && btnResetOps) {
    btnResetOpsSys.addEventListener('click', () => btnResetOps.click());
}

// ==============================================================================
// AI QUANT ANALYST CHATBOT LOGIC (OLLAMA / GPU ACCELERATED)
// ==============================================================================
let aiChatHistory = [];

function parseMarkdownToHtml(markdown) {
    if (!markdown) return '';
    let html = markdown
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;');

    // Code blocks ```lang ... ```
    html = html.replace(/```(?:[a-zA-Z]*\n)?([\s\S]*?)```/g, (match, p1) => {
        return `<pre><code>${p1.trim()}</code></pre>`;
    });

    // Inline code `code`
    html = html.replace(/`([^`]+)`/g, '<code>$1</code>');

    // Headers
    html = html.replace(/^### (.*$)/gim, '<h4 style="margin: 0.5rem 0 0.25rem; color: #93c5fd;">$1</h4>');
    html = html.replace(/^## (.*$)/gim, '<h3 style="margin: 0.6rem 0 0.3rem; color: #bfdbfe;">$1</h3>');
    html = html.replace(/^# (.*$)/gim, '<h2 style="margin: 0.75rem 0 0.4rem; color: #ffffff;">$1</h2>');

    // Bold & Italic
    html = html.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    html = html.replace(/\*([^*]+)\*/g, '<em>$1</em>');

    // Unordered lists
    html = html.replace(/^\s*[-•]\s+(.*)$/gim, '<li>$1</li>');
    html = html.replace(/(<li>[\s\S]*?<\/li>)/g, '<ul>$1</ul>');
    html = html.replace(/<\/ul>\s*<ul>/g, '');

    // Line breaks
    html = html.replace(/\n\n/g, '<br><br>').replace(/\n/g, '<br>');

    return html;
}

function appendChatMessage(role, htmlContent, author = null) {
    const container = document.getElementById('chat-messages-container');
    if (!container) return;

    const isUser = role === 'user';
    const now = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    const authorName = author || (isUser ? 'Tú (Trader)' : 'VinBot Quant Analyst');
    const avatar = isUser ? '👤' : '🤖';

    const msgEl = document.createElement('div');
    msgEl.className = `chat-msg ${role}`;
    msgEl.innerHTML = `
        <div class="chat-avatar">${avatar}</div>
        <div class="chat-bubble">
            <div class="chat-author">${authorName} <span class="chat-time">${now}</span></div>
            <div class="chat-content">${htmlContent}</div>
        </div>
    `;

    container.appendChild(msgEl);
    container.scrollTop = container.scrollHeight;
    return msgEl;
}

async function sendChatMessage(customPromptText = null) {
    const inputEl = document.getElementById('chat-user-input');
    const sendBtn = document.getElementById('chat-send-btn');
    const spinner = document.getElementById('chat-send-spinner');
    const container = document.getElementById('chat-messages-container');
    if (!inputEl) return;

    const messageText = (customPromptText !== null ? customPromptText : inputEl.value).trim();
    if (!messageText) return;

    // Clear input and reset height
    if (customPromptText === null) {
        inputEl.value = '';
        inputEl.style.height = 'auto';
    }

    // 1. Append user message
    appendChatMessage('user', messageText.replace(/</g, '&lt;').replace(/>/g, '&gt;'));

    // 2. Add temporary typing indicator
    const typingEl = document.createElement('div');
    typingEl.className = 'chat-msg assistant';
    typingEl.id = 'chat-temp-typing';
    typingEl.innerHTML = `
        <div class="chat-avatar">🤖</div>
        <div class="chat-bubble">
            <div class="chat-author">VinBot Quant Analyst <span class="chat-time">Analizando...</span></div>
            <div class="chat-typing">
                <span class="chat-typing-dot"></span>
                <span class="chat-typing-dot"></span>
                <span class="chat-typing-dot"></span>
            </div>
        </div>
    `;
    container.appendChild(typingEl);
    container.scrollTop = container.scrollHeight;

    // Disable send button while generating
    if (sendBtn) sendBtn.disabled = true;
    if (spinner) spinner.style.display = 'inline-block';

    try {
        const response = await fetch('/api/v1/dashboard/ai-chat', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                message: messageText,
                history: aiChatHistory
            })
        });

        if (response.status === 401) {
            window.location.reload();
            return;
        }

        if (!response.ok) {
            const errText = await response.text();
            let parsedErr = `Error del servidor (${response.status})`;
            try {
                const j = JSON.parse(errText);
                parsedErr = j.detail || j.message || parsedErr;
            } catch (_) {
                if (response.status === 504) {
                    parsedErr = 'Tiempo de espera agotado (504 Gateway Timeout). El modelo está procesando en CPU y tardó más de lo esperado. Reinicia la PC para restaurar aceleración GPU NVIDIA o usa un modelo más ligero (qwen2.5:3b).';
                }
            }
            throw new Error(parsedErr);
        }

        const data = await response.json();

        // Remove typing indicator
        if (typingEl && typingEl.parentNode) {
            typingEl.parentNode.removeChild(typingEl);
        }

        const replyRaw = data.reply || data.detail || 'Sin respuesta del modelo.';
        const parsedReply = parseMarkdownToHtml(replyRaw);

        appendChatMessage('assistant', parsedReply);

        // Update in-memory history (last 6 turns)
        aiChatHistory.push({ role: 'user', content: messageText });
        aiChatHistory.push({ role: 'assistant', content: replyRaw });
        if (aiChatHistory.length > 12) {
            aiChatHistory = aiChatHistory.slice(-12);
        }

    } catch (err) {
        console.error('Error contacting AI Analyst:', err);
        if (typingEl && typingEl.parentNode) {
            typingEl.parentNode.removeChild(typingEl);
        }
        appendChatMessage(
            'assistant',
            `<span style="color: #f87171;">⚠️ Error de conexión con el servidor de IA local: ${err.message}</span>`
        );
    } finally {
        if (sendBtn) sendBtn.disabled = false;
        if (spinner) spinner.style.display = 'none';
        if (inputEl) inputEl.focus();
    }
}

// Check Ollama Local Engine Status
async function checkAIChatEngineStatus() {
    const badgeEl = document.getElementById('chat-status-badge');
    const infoEl = document.getElementById('chat-model-info');
    const pillEl = document.getElementById('nav-chat-pill');
    if (!badgeEl) return;

    try {
        const res = await fetch('/api/v1/dashboard/ai-chat/status');
        if (res.ok) {
            const data = await res.json();
            if (data.online) {
                badgeEl.textContent = data.model_available ? 'NVIDIA GPU Activa' : 'Modelo Pendiente';
                badgeEl.className = `regime-tag ${data.model_available ? 'trending' : 'ranging'}`;
                if (pillEl) {
                    pillEl.textContent = data.target_model;
                    pillEl.style.background = 'rgba(16, 185, 129, 0.25)';
                    pillEl.style.color = '#34d399';
                }
                if (infoEl) {
                    infoEl.textContent = `Modelo: ${data.target_model} (Local en Acer Predator) | ${data.message}`;
                }
            } else {
                badgeEl.textContent = 'Ollama Offline';
                badgeEl.className = 'regime-tag highvolatility';
                if (pillEl) {
                    pillEl.textContent = 'Offline';
                    pillEl.style.background = 'rgba(239, 68, 68, 0.2)';
                    pillEl.style.color = '#f87171';
                }
                if (infoEl) {
                    infoEl.textContent = `Servidor Ollama no detectado. Inicia en terminal con: ollama serve`;
                }
            }
        }
    } catch (e) {
        console.debug('Could not fetch AI chat status', e);
    }
}

// Quick Prompt Listeners
document.querySelectorAll('.quick-prompt-btn').forEach(btn => {
    btn.addEventListener('click', () => {
        const prompt = btn.getAttribute('data-prompt');
        if (prompt) {
            sendChatMessage(prompt);
        }
    });
});

// Clear Chat Button Listener
const btnClearChat = document.getElementById('chat-btn-clear');
if (btnClearChat) {
    btnClearChat.addEventListener('click', () => {
        aiChatHistory = [];
        const container = document.getElementById('chat-messages-container');
        if (container) {
            container.innerHTML = `
                <div class="chat-msg assistant">
                    <div class="chat-avatar">🤖</div>
                    <div class="chat-bubble">
                        <div class="chat-author">VinBot Quant Analyst <span class="chat-time">Reiniciado</span></div>
                        <div class="chat-content">
                            Historial reiniciado. Estoy listo para responder consultas analíticas sobre tus operaciones, comisiones y estrategias en tiempo real.
                        </div>
                    </div>
                </div>
            `;
        }
    });
}

// Chat Textarea Enter / Auto-resize Listeners
const chatInputTextarea = document.getElementById('chat-user-input');
if (chatInputTextarea) {
    chatInputTextarea.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && !e.shiftKey) {
            e.preventDefault();
            sendChatMessage();
        }
    });

    chatInputTextarea.addEventListener('input', function () {
        this.style.height = 'auto';
        this.style.height = Math.min(this.scrollHeight, 120) + 'px';
    });
}

const chatForm = document.getElementById('chat-input-form');
if (chatForm) {
    chatForm.addEventListener('submit', (e) => {
        e.preventDefault();
        sendChatMessage();
    });
}

// Initial check for Ollama status
checkAIChatEngineStatus();

// Initial fetch and start polling interval
fetchMetrics();
setInterval(fetchMetrics, 10000);

// Initial historical chart load
fetchHistoricalData(currentChartSymbol, currentChartInterval);

// Initial news wall load (populates sidebar badge and feed)
loadNewsWall();
