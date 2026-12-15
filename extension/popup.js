// ─── Попап и боковая панель (side_panel.html — та же разметка, что popup.html):
// состояние связи сверху, последние запросы ниже ───────────────────

const TYPE_TITLES = {
  GEN_IMG: 'Генерация',
  UPSCALE: 'Апскейл 2K',
  UPLOAD: 'Загрузка референса',
  CREATE_PROJECT: 'Новый проект',
};

// Коды ошибок расширения — человеческим языком. Остальное показываем как есть.
function describeError(error) {
  const e = String(error || '');
  if (!e) return '';
  if (e.includes('NO_BATCH_CONFIG')) return 'Нет страницы Flow на связи. Откройте flow.google.com';
  if (e.includes('JOB_DEADLINE')) return 'Браузер слишком долго готовил запрос. Повторите';
  if (e.includes('CAPTCHA_FAILED')) return 'Не выдался токен reCAPTCHA. Обновите вкладку Flow';
  if (e.includes('TAB_ASLEEP')) return 'Вкладка Flow уснула. Откройте её';
  const http = e.match(/^API_(\d{3})/);
  if (http) return `Google ответил ошибкой HTTP ${http[1]}`;
  return e.length > 90 ? e.slice(0, 90) + '…' : e;
}

function formatTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d)) return '';
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}

function formatDuration(fromIso, toIso) {
  const ms = new Date(toIso) - new Date(fromIso);
  if (!(ms >= 0)) return '';
  const s = Math.round(ms / 1000);
  return s < 60 ? `${s} с` : `${Math.floor(s / 60)} мин ${s % 60} с`;
}

function escHtml(str) {
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function refsLabel(n) {
  if (!n) return '';
  const m10 = n % 10, m100 = n % 100;
  const word = m10 === 1 && m100 !== 11 ? 'референс'
    : m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14) ? 'референса' : 'референсов';
  return `${n} ${word}`;
}

// ─── Журнал ────────────────────────────────────────────────────

const openIds = new Set(); // раскрытые строки переживают обновление журнала
let currentLog = [];

function detailFields(entry) {
  // Ответ batchexecute начинается со служебного «)]}'» и длины блока — убираем
  const response = String(entry.responseSummary || '').replace(/^\)\]\}'\s*\d*\s*/, '');
  return [
    ['Вызов', entry.url],
    ['Ошибка', entry.error, 'err'],
    [`Ответ${entry.httpStatus ? ` (HTTP ${entry.httpStatus})` : ''}`, response],
    ['Запрос', entry.payloadSummary],
  ].filter(([, v]) => v).map(([l, v, c]) => [l, String(v), c]);
}

function entryHtml(entry) {
  const status = entry.status || 'processing';
  const done = status === 'success' || status === 'COMPLETED';
  const failed = status === 'failed' || status === 'FAILED';
  const meta = entry.meta || {};
  const title = TYPE_TITLES[entry.type] || entry.type || 'Запрос';

  let head;
  if (meta.model && (entry.type === 'GEN_IMG' || entry.type === 'UPSCALE')) {
    // «16:9 (ближайший к 21:9)» в узкую строку не влезает — оставляем сам формат
    const ratio = String(meta.ratio || '').replace(/\s*\(.*\)$/, '');
    const parts = [ratio, meta.size].filter(Boolean).map(escHtml);
    const prefix = entry.type === 'UPSCALE' ? 'Апскейл · ' : '';
    head = `${prefix}<span class="model">${escHtml(meta.model)}</span>${parts.length ? ' · ' + parts.join(' · ') : ''}`;
  } else {
    head = escHtml(title);
  }

  let sub, subClass = '';
  if (failed) {
    sub = escHtml(describeError(entry.error));
    subClass = ' err';
  } else if (done) {
    const extra = [formatDuration(entry.time, entry.finishedAt), refsLabel(meta.refs)].filter(Boolean);
    sub = 'Готово' + (extra.length ? ' за ' + extra.join(' · ') : '');
  } else {
    sub = 'Выполняется…';
  }

  const icon = done ? '<span class="ico ok">✓</span>'
    : failed ? '<span class="ico bad">✕</span>'
    : '<span class="ico proc">◌</span>';

  // Каждое поле — одна строка с многоточием; целиком — кнопкой «Скопировать»
  const fields = detailFields(entry);
  const details = fields.length
    ? fields.map(([label, value, cls]) =>
        `<div class="d-label">${escHtml(label)}</div><div class="d-value${cls ? ' ' + cls : ''}" title="${escHtml(value.slice(0, 300))}">${escHtml(value)}</div>`)
      .join('') + '<button class="d-copy">Скопировать подробности</button>'
    : '';

  const id = escHtml(entry.id || '');
  return `<div class="entry${openIds.has(entry.id) ? ' open' : ''}" data-id="${id}">
    <div class="entry-row">
      ${icon}
      <div class="entry-main">
        <div class="entry-head">${head}</div>
        <div class="entry-sub${subClass}">${sub}</div>
      </div>
      <span class="entry-time">${escHtml(formatTime(entry.time))}</span>
    </div>
    ${details ? `<div class="details">${details}</div>` : ''}
  </div>`;
}

function renderLog(entries) {
  const list = document.getElementById('log-list');
  currentLog = entries || [];
  if (!entries || entries.length === 0) {
    list.innerHTML = '<div class="empty">Запросов пока не было</div>';
    return;
  }
  list.innerHTML = entries.slice(0, 30).map(entryHtml).join('');
}

document.getElementById('log-list').addEventListener('click', (ev) => {
  const copyBtn = ev.target.closest('.d-copy');
  if (copyBtn) {
    const id = copyBtn.closest('.entry').dataset.id;
    const entry = currentLog.find((e) => String(e.id) === id);
    if (!entry) return;
    const text = [
      `${entry.type || ''} ${entry.time || ''}`.trim(),
      entry.meta ? `Модель: ${[entry.meta.model, entry.meta.ratio, entry.meta.size].filter(Boolean).join(' · ')}` : '',
      ...detailFields(entry).map(([l, v]) => `${l}: ${v}`),
    ].filter(Boolean).join('\n');
    navigator.clipboard.writeText(text).then(() => {
      copyBtn.textContent = 'Скопировано';
      setTimeout(() => { copyBtn.textContent = 'Скопировать подробности'; }, 1500);
    }).catch(() => { copyBtn.textContent = 'Не удалось скопировать'; });
    return;
  }
  const row = ev.target.closest('.entry-row');
  if (!row) return;
  const entry = row.closest('.entry');
  if (!entry.querySelector('.details')) return;
  entry.classList.toggle('open');
  const id = entry.dataset.id;
  if (entry.classList.contains('open')) {
    openIds.add(id);
    // Раскрытая строка целиком в поле зрения, без ручной прокрутки
    entry.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  } else {
    openIds.delete(id);
  }
});

// ─── Состояние ─────────────────────────────────────────────────

function setDot(id, cls) {
  document.getElementById(id).className = 'dot' + (cls ? ' ' + cls : '');
}

function renderStatus(s) {
  if (!s) return;
  const proxyVal = document.getElementById('val-proxy');
  const reconnect = document.getElementById('btn-reconnect');
  const summary = document.getElementById('summary');

  reconnect.hidden = !s.manualDisconnect;
  // «Отключить» — только в боковой панели (в попапе скрыт стилями)
  document.getElementById('btn-disconnect').hidden = !!s.manualDisconnect;
  proxyVal.hidden = !!s.manualDisconnect;
  if (s.manualDisconnect) {
    setDot('dot-proxy', '');
  } else if (s.connected) {
    setDot('dot-proxy', 'ok');
    proxyVal.textContent = s.proxyHost || 'на связи';
  } else {
    setDot('dot-proxy', 'bad');
    proxyVal.textContent = 'не отвечает';
  }

  const flowVal = document.getElementById('val-flow');
  const frames = s.flowFrames || 0;
  if (frames > 0) {
    setDot('dot-flow', 'ok');
    flowVal.textContent = s.flowTabs > 0 ? 'открыта' : 'во вкладке SillyTavern';
  } else if (s.flowTabs > 0) {
    setDot('dot-flow', 'warn');
    flowVal.textContent = 'открыта, но не на связи';
  } else {
    setDot('dot-flow', 'bad');
    flowVal.textContent = 'не открыта';
  }

  // Фреймов больше, чем вкладок Flow, — значит, есть встроенный в таверну
  setDot('dot-embed', frames > (s.flowTabs || 0) ? 'ok' : '');

  const m = s.metrics || {};
  document.getElementById('m-total').textContent = m.requestCount || 0;
  document.getElementById('m-success').textContent = m.successCount || 0;
  document.getElementById('m-failed').textContent = m.failedCount || 0;

  if (s.manualDisconnect) summary.textContent = 'Отключено вручную';
  else if (!s.connected) summary.textContent = 'Прокси не запущен — запустите main.py';
  else if (frames === 0) summary.textContent = 'Откройте страницу Flow';
  else if (s.state === 'running') summary.textContent = 'Выполняется запрос…';
  else summary.textContent = 'Всё работает';
}

function refreshStatus() {
  chrome.runtime.sendMessage({ type: 'STATUS' }, (data) => {
    if (chrome.runtime.lastError) return;
    renderStatus(data);
  });
}

chrome.runtime.onMessage.addListener((msg) => {
  if (msg.type === 'STATUS_PUSH') refreshStatus();
  if (msg.type === 'REQUEST_LOG_UPDATE') renderLog(msg.log);
});

// ─── Кнопки ────────────────────────────────────────────────────

document.getElementById('btn-panel').addEventListener('click', () => {
  chrome.windows.getCurrent((win) => {
    chrome.sidePanel.open({ windowId: win.id });
  });
});

document.getElementById('btn-reconnect').addEventListener('click', () => {
  chrome.runtime.sendMessage({ type: 'RECONNECT' }, () => setTimeout(refreshStatus, 500));
});

document.getElementById('btn-disconnect').addEventListener('click', () => {
  chrome.runtime.sendMessage({ type: 'DISCONNECT' }, () => refreshStatus());
});

document.getElementById('btn-flow').addEventListener('click', () => {
  chrome.runtime.sendMessage({ type: 'OPEN_FLOW_TAB' }, () => {});
});

document.getElementById('btn-token').addEventListener('click', () => {
  const btn = document.getElementById('btn-token');
  btn.textContent = 'Обновляю…';
  chrome.runtime.sendMessage({ type: 'REFRESH_TOKEN' }, (res) => {
    btn.textContent = res?.ok ? 'Токен обновлён' : 'Не вышло';
    setTimeout(() => { btn.textContent = 'Обновить токен'; refreshStatus(); }, 1500);
  });
});

// Защиту flow.google.com от встраивания статическое правило снимает только
// для таверны на localhost. Для таверны на чужом хостинге — временное правило
// сессии: только эта вкладка и только её сайт. Удаляется при закрытии вкладки.
async function allowFlowIframeInTab(tab) {
  let host;
  try { host = new URL(tab.url).hostname; } catch { return; }
  if (!host) return;
  await chrome.declarativeNetRequest.updateSessionRules({
    removeRuleIds: [tab.id],
    addRules: [{
      id: tab.id,
      priority: 1,
      action: {
        type: 'modifyHeaders',
        responseHeaders: [
          { header: 'X-Frame-Options', operation: 'remove' },
          { header: 'Content-Security-Policy', operation: 'remove' },
        ],
      },
      condition: {
        urlFilter: '||flow.google.com^',
        resourceTypes: ['sub_frame'],
        tabIds: [tab.id],
        initiatorDomains: [host, 'flow.google.com'],
      },
    }],
  });
}

document.getElementById('btn-embed').addEventListener('click', () => {
  chrome.tabs.query({ active: true, currentWindow: true }, async (tabs) => {
    if (!tabs[0]) return;
    try { await allowFlowIframeInTab(tabs[0]); } catch (e) { console.error('Не смогли разрешить iframe Flow:', e); }
    chrome.scripting.executeScript({
      target: { tabId: tabs[0].id },
      files: ['keepalive.js', 'st_injector.js'],
    }).then(() => {
      setTimeout(refreshStatus, 3000);
    }).catch((err) => {
      console.error('Не смогли встроить Flow во вкладку:', err);
    });
  });
});

// Звуковой keepalive: единственное, что мешает Android заморозить вкладку,
// но он забирает аудиофокус — поэтому пусть выключается одним нажатием.
const audioBtn = document.getElementById('btn-audio');

function renderAudioBtn(enabled) {
  audioBtn.textContent = enabled ? 'Включён' : 'Выключен';
  setDot('dot-audio', enabled ? 'ok' : 'warn');
  audioBtn.title = enabled
    ? 'Неслышимый звук не даёт Android усыпить вкладку. Нажмите, чтобы выключить (музыка в других приложениях перестанет ставиться на паузу).'
    : 'Защита от засыпания выключена — на телефоне прокси будет отваливаться. Нажмите, чтобы включить.';
}

// Отдельный ключ, а не прежний audioKeepalive: тот записывала и пауза из
// шторки, и у многих он застрял в false (см. keepalive.js)
chrome.storage.local.get('audioKeepaliveOff', ({ audioKeepaliveOff }) => {
  renderAudioBtn(audioKeepaliveOff !== true);
});

audioBtn.addEventListener('click', () => {
  chrome.storage.local.get('audioKeepaliveOff', ({ audioKeepaliveOff }) => {
    const next = audioKeepaliveOff === true; // было выключено -> включаем
    chrome.storage.local.set({ audioKeepaliveOff: !next }, () => {
      renderAudioBtn(next);
      // Настройка читается при старте content script — нужна перезагрузка
      // вкладки. Но только той, где звук и играет (Flow или таверна на
      // localhost): раньше перезагружалась любая активная вкладка, и на чужом
      // сайте пропадал несохранённый текст. Таверну на хостинге тоже не
      // трогаем — после перезагрузки с неё слетит встроенный Flow.
      chrome.tabs.query({ active: true, currentWindow: true }, (tabs) => {
        const tab = tabs[0];
        let host = '';
        try { host = new URL(tab?.url || '').hostname; } catch {}
        if (tab?.id != null && ['flow.google.com', 'localhost', '127.0.0.1'].includes(host)) {
          chrome.tabs.reload(tab.id);
        }
      });
    });
  });
});

// ─── Старт ─────────────────────────────────────────────────────

refreshStatus();
chrome.runtime.sendMessage({ type: 'REQUEST_LOG' }, (data) => {
  if (chrome.runtime.lastError) return;
  if (data && data.log) renderLog(data.log);
});
// Длительность «Выполняется…» и состояние вкладок без событий не обновляются
setInterval(refreshStatus, 3000);
