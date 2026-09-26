const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];
const REPORT_LABELS = {
  market_report: '市場分析', sentiment_report: 'センチメント分析',
  news_report: 'ニュース分析', fundamentals_report: 'ファンダメンタルズ分析',
  investment_plan: '投資プラン', trader_investment_plan: 'トレーダー判断',
  final_trade_decision: '最終判断'
};
let config = null;
let selectedMarket = 'US';
let timer = null;
let startedAt = null;

function setMessage(text = '') {
  const el = $('#message');
  el.textContent = text;
  el.classList.toggle('hidden', !text);
}

function formatNumber(value) {
  return Number(value || 0).toLocaleString('ja-JP');
}

function formatDate(value) {
  if (!value) return '—';
  return new Intl.DateTimeFormat('ja-JP', {dateStyle: 'medium', timeStyle: 'short'}).format(new Date(value));
}

function switchView(view) {
  $$('.nav-item').forEach((el) => el.classList.toggle('active', el.dataset.view === view));
  $$('.view').forEach((el) => el.classList.remove('active'));
  $(`#${view}-view`).classList.add('active');
  $('#page-title').textContent = view === 'analysis' ? '新規分析' : '分析履歴';
  if (view === 'history') loadHistory();
}

function renderMarkets() {
  const root = $('#market-options');
  root.replaceChildren();
  for (const market of config.markets) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = `market-button${market.id === selectedMarket ? ' active' : ''}`;
    button.innerHTML = `<b>${market.label}</b><small>${market.example}</small>`;
    button.addEventListener('click', () => {
      selectedMarket = market.id;
      $('#ticker').value = market.example;
      renderMarkets();
    });
    root.append(button);
  }
}

function fillSelect(select, options, selected) {
  select.replaceChildren();
  for (const option of options) {
    const el = document.createElement('option');
    el.value = option.id;
    el.textContent = option.label;
    el.selected = option.id === selected;
    select.append(el);
  }
}

function selectedProvider() {
  return config.providers.find((item) => item.id === $('#provider').value);
}

function refreshModels(useDefaults = true) {
  const provider = selectedProvider();
  if (!provider) return;
  const quickDefault = useDefaults && provider.id === config.provider ? config.quick_model : provider.quick_models[0]?.id;
  const deepDefault = useDefaults && provider.id === config.provider ? config.deep_model : provider.deep_models[0]?.id;
  fillSelect($('#quick-model'), provider.quick_models, quickDefault);
  fillSelect($('#deep-model'), provider.deep_models, deepDefault);
  $('#provider-pill').textContent = provider.label;
}

async function loadConfig() {
  const response = await fetch('/api/config');
  config = await response.json();
  const providerSelect = $('#provider');
  providerSelect.replaceChildren();
  for (const provider of config.providers) {
    const option = document.createElement('option');
    option.value = provider.id;
    option.textContent = `${provider.label}${provider.configured ? '' : '（未設定）'}`;
    option.disabled = !provider.configured;
    option.selected = provider.id === config.provider;
    providerSelect.append(option);
  }
  fillSelect($('#research-depth'), (config.research_depths || [{id: 1, label: '浅い'}]).map((d) => ({id: String(d.id), label: `${d.id} 回 — ${d.label}`})), '1');
  renderMarkets();
  refreshModels(true);
  $('#system-status').textContent = 'バックエンド接続済み';
}

function showJob(job) {
  $('#empty-state').classList.add('hidden');
  $('#job-state').classList.remove('hidden');
  $('#job-ticker').textContent = job.ticker;
  $('#job-meta').textContent = `${job.provider} / ${job.quick_model} / 深さ ${job.research_depth || 1}${job.portfolio ? ' / 保有考慮' : ''}`;
  $('#progress-label').textContent = job.progress || job.status;
  const width = job.status === 'queued' ? 12 : job.status === 'running' ? 56 : 100;
  $('#progress-bar').style.width = `${width}%`;
  if (startedAt) $('#elapsed').textContent = `${Math.max(0, Math.round((Date.now() - startedAt) / 1000))}秒`;
}

function metric(label, value) {
  const div = document.createElement('div');
  div.className = 'metric';
  const span = document.createElement('span'); span.textContent = label;
  const strong = document.createElement('strong'); strong.textContent = value;
  div.append(span, strong);
  return div;
}

function renderResult(job, target = $('#result')) {
  const result = job.result || {};
  const usage = job.usage || {};
  target.replaceChildren();
  target.classList.remove('hidden');

  const head = document.createElement('div'); head.className = 'result-head';
  const title = document.createElement('div');
  const eyebrow = document.createElement('p'); eyebrow.className = 'step'; eyebrow.textContent = `${job.ticker} / ${job.trade_date}`;
  const h2 = document.createElement('h2'); h2.textContent = result.decision || (job.error ? '分析失敗' : '結果');
  title.append(eyebrow, h2);
  const badge = document.createElement('span'); badge.className = `result-badge${job.status === 'failed' ? ' error-text' : ''}`; badge.textContent = job.status === 'completed' ? 'COMPLETED' : 'FAILED';
  head.append(title, badge); target.append(head);

  const metrics = document.createElement('div'); metrics.className = 'metrics';
  const totalTokens = Number(usage.tokens_in || 0) + Number(usage.tokens_out || 0);
  metrics.append(
    metric('入力トークン', formatNumber(usage.tokens_in)),
    metric('出力トークン', formatNumber(usage.tokens_out)),
    metric('分析の深さ', `${job.research_depth || 1} 回`),
    metric('保有状況', job.portfolio ? `考慮（${(job.portfolio.positions || []).length} 銘柄）` : '考慮なし'),
    metric('合計トークン', formatNumber(totalTokens)),
    metric('LLM呼び出し', formatNumber(usage.llm_calls))
  );
  target.append(metrics);
  if (job.error) {
    const error = document.createElement('div'); error.className = 'message'; error.textContent = job.error; target.append(error);
  }

  const reports = document.createElement('div'); reports.className = 'reports';
  for (const [key, text] of Object.entries(result.reports || {})) {
    const details = document.createElement('details'); details.open = key === 'final_trade_decision';
    const summary = document.createElement('summary'); summary.textContent = REPORT_LABELS[key] || key;
    const pre = document.createElement('pre'); pre.textContent = text;
    details.append(summary, pre); reports.append(details);
  }
  if (reports.children.length) target.append(reports);
}

async function poll(id) {
  try {
    const response = await fetch(`/api/jobs/${id}`);
    const job = await response.json();
    if (!response.ok) throw new Error(job.error || 'ジョブ取得に失敗しました。');
    showJob(job);
    if (job.status === 'queued' || job.status === 'running') {
      timer = setTimeout(() => poll(id), 2000);
      return;
    }
    $('#submit').disabled = false;
    renderResult(job);
    await loadHistory();
  } catch (error) {
    $('#submit').disabled = false;
    setMessage(error.message);
  }
}

// ---- 保有状況（ブラウザに記憶）
const PORTFOLIO_KEY = 'research-desk-portfolio';
function positionRow(pos = {}) {
  const row = document.createElement('div'); row.className = 'position-row';
  row.innerHTML = `<label><span>銘柄</span><input class="pos-ticker" maxlength="32" placeholder="NVDA / 7203.T"></label>
    <label><span>数量（売りはマイナス）</span><input class="pos-qty" type="number" step="any"></label>
    <label><span>平均取得単価</span><input class="pos-price" type="number" step="any" min="0"></label>
    <button type="button" class="secondary pos-remove" title="削除">×</button>`;
  row.querySelector('.pos-ticker').value = pos.ticker || '';
  row.querySelector('.pos-qty').value = pos.quantity ?? '';
  row.querySelector('.pos-price').value = pos.average_price ?? '';
  row.querySelector('.pos-remove').addEventListener('click', () => { row.remove(); savePortfolio(); });
  row.addEventListener('input', savePortfolio);
  $('#positions').append(row);
}
function readPortfolio() {
  const num = (v) => (v === '' || v === null || v === undefined ? null : Number(v));
  return {
    cash: num($('#portfolio-cash').value),
    currency: $('#portfolio-currency').value,
    positions: $$('.position-row').map((row) => ({
      ticker: row.querySelector('.pos-ticker').value.trim(),
      quantity: num(row.querySelector('.pos-qty').value),
      average_price: num(row.querySelector('.pos-price').value),
    })).filter((p) => p.ticker && p.quantity !== null),
  };
}
function updatePortfolioSummary() {
  const on = $('#portfolio-enabled').checked;
  const p = readPortfolio();
  $('#portfolio-summary').textContent = on ? `（渡す: 現金 ${p.cash ?? '—'} ${p.currency}・保有 ${p.positions.length} 銘柄）` : '（使わない）';
}
function savePortfolio() {
  try { localStorage.setItem(PORTFOLIO_KEY, JSON.stringify({enabled: $('#portfolio-enabled').checked, ...readPortfolio()})); } catch (e) { /* 保存できなくても続行 */ }
  updatePortfolioSummary();
}
function restorePortfolio() {
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem(PORTFOLIO_KEY) || 'null'); } catch (e) { saved = null; }
  $('#portfolio-enabled').checked = Boolean(saved?.enabled);
  $('#portfolio-cash').value = saved?.cash ?? '';
  if (saved?.currency) $('#portfolio-currency').value = saved.currency;
  (saved?.positions?.length ? saved.positions : [{}]).forEach(positionRow);
  updatePortfolioSummary();
}

async function submitAnalysis(event) {
  event.preventDefault();
  setMessage();
  $('#result').classList.add('hidden');
  $('#submit').disabled = true;
  startedAt = Date.now();
  clearTimeout(timer);
  const payload = {
    ticker: $('#ticker').value,
    trade_date: $('#trade-date').value,
    analysts: $$('[name=analyst]:checked').map((item) => item.value),
    provider: $('#provider').value,
    quick_model: $('#quick-model').value,
    deep_model: $('#deep-model').value,
    research_depth: Number($('#research-depth').value || 1),
    portfolio: $('#portfolio-enabled').checked ? readPortfolio() : null
  };
  try {
    const response = await fetch('/api/analyze', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
    const job = await response.json();
    if (!response.ok) throw new Error(job.error || '分析を開始できませんでした。');
    showJob(job);
    poll(job.id);
  } catch (error) {
    $('#submit').disabled = false;
    setMessage(error.message);
  }
}

async function loadHistory() {
  const root = $('#history-list');
  root.innerHTML = '<div class="history-empty">履歴を読み込んでいます…</div>';
  try {
    const response = await fetch('/api/history?limit=50');
    const data = await response.json();
    root.replaceChildren();
    if (!data.items.length) {
      root.innerHTML = '<div class="history-empty">保存された分析はまだありません。</div>';
      return;
    }
    for (const item of data.items) {
      const row = document.createElement('button'); row.type = 'button'; row.className = 'history-row';
      const ticker = document.createElement('strong'); ticker.textContent = item.ticker;
      const decision = document.createElement('span'); decision.textContent = item.decision || item.error || '結果なし';
      const created = document.createElement('span'); created.textContent = formatDate(item.created_at);
      const provider = document.createElement('em'); provider.textContent = item.provider;
      row.append(ticker, decision, created, provider);
      row.addEventListener('click', () => loadHistoryDetail(item.id));
      root.append(row);
    }
  } catch (error) {
    root.innerHTML = `<div class="history-empty error-text">${error.message}</div>`;
  }
}

async function loadHistoryDetail(id) {
  const response = await fetch(`/api/history/${id}`);
  const item = await response.json();
  if (!response.ok) throw new Error(item.error || '履歴を取得できませんでした。');
  renderResult(item, $('#history-detail'));
  $('#history-detail').scrollIntoView({behavior: 'smooth', block: 'start'});
}

document.addEventListener('DOMContentLoaded', async () => {
  $('#trade-date').value = new Date().toISOString().slice(0, 10);
  $$('.nav-item').forEach((item) => item.addEventListener('click', () => switchView(item.dataset.view)));
  $('#provider').addEventListener('change', () => refreshModels(false));
  $('#analysis-form').addEventListener('submit', submitAnalysis);
  $('#add-position').addEventListener('click', () => { positionRow(); savePortfolio(); });
  ['#portfolio-enabled', '#portfolio-cash', '#portfolio-currency'].forEach((sel) => $(sel).addEventListener('input', savePortfolio));
  $('#portfolio-enabled').addEventListener('change', savePortfolio);
  restorePortfolio();
  $('#refresh-history').addEventListener('click', loadHistory);
  try {
    await loadConfig();
    await loadHistory();
  } catch (error) {
    $('#system-status').textContent = '接続エラー';
    setMessage(error.message);
  }
});
