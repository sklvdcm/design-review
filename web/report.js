import {widths, measurementsEnabled, state, $, escapeHtml, icon, api} from './core.js';
import {openEditDialog, retryWidth} from './setup.js';
import {renderMeasurements} from './measurements.js';

const statusNames = {pending:'Ожидает',reference:'Макет Figma',capture:'Снимок страницы',compare:'Сравнение',ready:'Готово',error:'Ошибка',expired:'Снимки удалены',not_found:'Нет варианта'};
export async function loadRun() {
  try {
    const run = await api(`/api/review-runs/${state.runId}`);
    state.configId = run.configId;
    state.projectId = run.projectId;
    const activeWidths = run.requestedWidths || widths.filter(width => run.variants[String(width)]?.status !== 'not_found');
    if (!activeWidths.includes(state.width)) state.width = activeWidths[0] || 1440;
    state.targetUrl = run.configSnapshot?.variants?.[String(state.width)]?.targetUrl || run.targetUrl;
    $('runStatus').textContent = run.status === 'running' ? 'Проверка выполняется. Готовые размеры уже доступны.' : '';
    $('runStatus').classList.toggle('hidden', run.status !== 'running');
    renderModeNav();
    $('tabs').innerHTML = activeWidths.map(width => {
      const variant = run.variants[String(width)] || {};
      const device = width === 1440 ? 'monitor' : width === 1024 ? 'tablet' : 'smartphone';
      const count = variant.status === 'ready' ? ` · ${variant.findingsCount || 0} замечаний` : '';
      return `<button type="button" class="tab" role="tab" data-tab="${width}" aria-selected="${state.width === width}" tabindex="${state.width === width ? 0 : -1}" title="${escapeHtml((statusNames[variant.status] || variant.status || '—') + count)}">${icon(device)}${width}</button>`;
    }).join('');
    if (window.innerWidth < 700) {
      const activeTab = document.querySelector(`[data-tab="${state.width}"]`);
      $('tabs').scrollLeft = activeTab.offsetLeft - $('tabs').offsetLeft - ($('tabs').clientWidth - activeTab.clientWidth) / 2;
    }
    document.querySelectorAll('[data-tab]').forEach(button => button.onclick = () => selectWidth(Number(button.dataset.tab)));
    $('tabs').onkeydown = event => {
      if (!['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) return;
      event.preventDefault();
      const index = activeWidths.indexOf(state.width);
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? activeWidths.length - 1 : (index + (event.key === 'ArrowRight' ? 1 : activeWidths.length - 1)) % activeWidths.length;
      selectWidth(activeWidths[next]); document.querySelector(`[data-tab="${activeWidths[next]}"]`).focus();
    };
    const selected = run.variants[String(state.width)];
    if (selected.status === 'ready') {
      if (!state.variant || state.variant.width !== state.width || state.variant.findings.length !== selected.findingsCount) await loadVariant();
    }
    else {
      const needsLogin = selected.status === 'error' && /требуется вход|\/auth\/login/i.test(selected.error || '');
      const errorStage = {reference:'Ошибка получения Figma',capture:'Ошибка открытия реализации',compare:'Ошибка сравнения'}[selected.errorStage] || 'Ошибка проверки';
      $('variantReport').innerHTML = `<div class="empty-panel"><div>${['pending','reference','capture','compare'].includes(selected.status) ? '<span class="loading-spinner" aria-hidden="true"></span>' : ''}<p>${selected.status === 'error' ? `<strong>${errorStage}</strong><br>${escapeHtml(selected.error || 'Ошибка')}` : selected.status === 'not_found' ? 'Для этого размера не выбран фрейм Figma.' : selected.status === 'expired' ? 'Срок хранения снимков истёк. Запустите проверку снова.' : `${escapeHtml(statusNames[selected.status])}…`}</p>${selected.status === 'error' ? `<p>Шаг: ${escapeHtml(statusNames[selected.errorStage] || 'Подготовка макета')}</p>${selected.finalUrl ? `<p>Открыт адрес: <code>${escapeHtml(selected.finalUrl)}</code></p>` : ''}${selected.errorScreenshotUrl ? `<img class="error-screenshot" src="${escapeHtml(selected.errorScreenshotUrl)}" alt="Состояние страницы при ошибке">` : ''}<div class="error-actions"><button type="button" id="retryWidthBtn" class="workspace-button active">Повторить только ${state.width} px</button><button type="button" id="editErrorBtn" class="workspace-button">Изменить настройки</button></div>` : ''}${needsLogin ? '<div class="auth-actions"><button type="button" id="loginBtn" class="workspace-button active">Войти для снимков</button><p id="loginStatus">Войдите в тестовую страницу и откройте проверяемый адрес.</p></div>' : ''}</div></div>`;
      if (needsLogin) $('loginBtn').onclick = startBrowserLogin;
      if (selected.status === 'error') { $('retryWidthBtn').onclick = () => retryWidth(state.width); $('editErrorBtn').onclick = openEditDialog; }
    }
    if (run.status === 'complete') { clearInterval(state.timer); state.timer = null; }
  } catch (error) { $('variantReport').innerHTML = `<div class="message error">${escapeHtml(error.message)}</div>`; }
}
async function startBrowserLogin() {
  const button = $('loginBtn'), status = $('loginStatus');
  let viewer, active = false, previousUrl = null;
  button.disabled = true; button.textContent = 'Открываем браузер…';
  try {
    const session = await api('/api/browser-sessions', {method:'POST', body:JSON.stringify({targetUrl:state.targetUrl})});
    status.textContent = 'Кликните по полю в превью и вводите текст с клавиатуры. После входа откройте проверяемую страницу.';
    button.textContent = 'Ожидаем вход…';
    viewer = document.createElement('div'); viewer.className = 'remote-browser';
    viewer.innerHTML = '<div class="remote-screen"><img id="remoteFrame" alt="Удалённый браузер тестовой страницы"><textarea class="remote-keyboard" aria-label="Ввод в тестовую страницу" autocomplete="off" autocapitalize="off" spellcheck="false"></textarea></div><button type="button" id="remoteNavigate">Открыть проверяемый адрес</button>';
    status.after(viewer);
    let pending = Promise.resolve();
    const send = action => (pending = pending.catch(() => {}).then(() => api(`/api/browser-sessions/${session.id}/actions`, {method:'POST', body:JSON.stringify(action)})));
    const image = viewer.querySelector('img');
    const keyboard = viewer.querySelector('.remote-keyboard');
    image.onclick = event => {
      const box = image.getBoundingClientRect();
      keyboard.style.left = `${event.clientX - box.left}px`;
      keyboard.style.top = `${event.clientY - box.top}px`;
      keyboard.focus({preventScroll:true});
      send({action:'click', x:(event.clientX-box.left)*1440/box.width, y:(event.clientY-box.top)*900/box.height}).catch(error => {status.textContent = error.message;});
    };
    image.onwheel = event => { event.preventDefault(); send({action:'scroll', deltaY:Math.max(-1000,Math.min(1000,event.deltaY))}).catch(() => {}); };
    keyboard.oninput = () => {
      if (keyboard.composing || !keyboard.value) return;
      const text = keyboard.value; keyboard.value = '';
      send({action:'type', text}).catch(error => {status.textContent = error.message;});
    };
    keyboard.oncompositionstart = () => { keyboard.composing = true; };
    keyboard.oncompositionend = () => { keyboard.composing = false; keyboard.oninput(); };
    keyboard.onkeydown = event => {
      let key = event.key;
      if ((event.ctrlKey || event.metaKey) && key.toLowerCase() === 'a') key = 'ControlOrMeta+A';
      else if (key === 'Tab' && event.shiftKey) key = 'Shift+Tab';
      if (!['Tab','Shift+Tab','Enter','Backspace','Delete','Escape','ArrowUp','ArrowDown','ArrowLeft','ArrowRight','Home','End','ControlOrMeta+A'].includes(key)) return;
      event.preventDefault();
      send({action:'key', key}).catch(error => {status.textContent = error.message;});
    };
    viewer.querySelector('#remoteNavigate').onclick = () => send({action:'navigate'}).catch(error => {status.textContent=error.message;});
    active = true;
    const updateFrame = async () => {
      if (!active) return;
      try {
        const response = await fetch(`/api/browser-sessions/${session.id}/frame`, {credentials:'same-origin', cache:'no-store'});
        if (response.ok) {
          const nextUrl = URL.createObjectURL(await response.blob());
          image.onload = () => { if (previousUrl) URL.revokeObjectURL(previousUrl); previousUrl = nextUrl; };
          image.src = nextUrl;
        }
      } catch {} finally { if (active) setTimeout(updateFrame, 900); }
    };
    updateFrame();
    while (true) {
      await new Promise(resolve => setTimeout(resolve, 2000));
      const result = await api(`/api/browser-sessions/${session.id}`);
      if (result.status === 'ready') {
        active = false;
        status.textContent = 'Вход сохранён. Запускаем проверку…';
        const run = await api(`/api/review-configs/${state.configId}/runs`, {method:'POST'});
        location.href = `/runs/${run.id}`;
        return;
      }
      if (result.status === 'error') { active = false; throw new Error(result.message); }
    }
  } catch (error) {
    active = false;
    if (previousUrl) URL.revokeObjectURL(previousUrl);
    viewer?.remove();
    status.textContent = error.message;
    button.disabled = false; button.textContent = 'Попробовать снова';
  }
}
function selectWidth(width) { state.width = width; state.variant = null; state.selectedText = 0; state.selectedMeasure = null; state.secondMeasure = null; loadRun(); }
function renderModeNav() {
  if (!measurementsEnabled && state.mode === 'measure') state.mode = 'diff';
  const modes = [['diff','Карта отличий'],['overlay','Наложение'],['side','Рядом'],['measure','Измерения']];
  $('modeNav').innerHTML = modes.map(([key,label]) => `<button type="button" class="workspace-button ${state.mode === key ? 'active' : ''}" data-mode="${key}" aria-pressed="${state.mode === key}" ${key === 'measure' && !measurementsEnabled ? 'disabled aria-disabled="true" title="Измерения временно недоступны"' : ''}>${label}</button>`).join('');
  $('modeNav').querySelectorAll('[data-mode]:not(:disabled)').forEach(button => button.onclick = () => {
    state.mode = button.dataset.mode;
    renderModeNav();
    if (state.variant) renderVariant();
  });
}
async function loadVariant() {
  state.variant = await api(`/api/review-runs/${state.runId}/variants/${state.width}`);
  renderVariant();
}
function renderFindings(variant) {
  const findings = variant.findings || [];
  const rows = findings.map(finding => `<article class="finding" data-finding-id="${escapeHtml(finding.id)}">
    <div><h3>${escapeHtml(finding.title || 'Визуальное отличие — требует проверки')}</h3>
    <p>${escapeHtml(finding.type === 'visual' ? 'Визуальное отличие — требует проверки' : finding.basis || '')}</p>
    <p>${Math.round(finding.region?.x || 0)}, ${Math.round(finding.region?.y || 0)} px</p></div>
    <label>Статус <select aria-label="Статус замечания: ${escapeHtml(finding.title || 'визуальное отличие')}" data-finding-status="${escapeHtml(finding.id)}">
      ${[['new','Новое'],['defect','Дефект'],['accepted','Допустимое отличие']].map(([value,label]) => `<option value="${value}" ${finding.status === value ? 'selected' : ''}>${label}</option>`).join('')}
    </select></label></article>`).join('');
  return `<section class="findings-section"><div class="findings-heading"><h2>Замечания</h2><span class="finding-count">${findings.length}</span></div>
    ${rows ? `<div class="finding-list">${rows}</div>` : '<p class="no-findings">Замечаний нет.</p>'}
    ${variant.omittedFindings ? `<p class="text-unmatched">Ещё ${variant.omittedFindings} замечаний скрыто.</p>` : ''}</section>`;
}
function bindFindingStatuses(variant) {
  document.querySelectorAll('[data-finding-status]').forEach(select => select.onchange = async () => {
    const finding = variant.findings.find(item => item.id === select.dataset.findingStatus);
    const previous = finding.status;
    select.disabled = true;
    try {
      const saved = await api(`/api/review-runs/${state.runId}/findings/${finding.id}`,
        {method:'PATCH', body:JSON.stringify({status:select.value})});
      finding.status = saved.status;
    } catch (error) {
      select.value = previous;
      alert(error.message);
    } finally { select.disabled = false; }
  });
}
const textFields = [['fontSize','Размер шрифта','px'],['lineHeight','Высота строки','px'],['fontWeight','Начертание',''],['fontFamily','Семейство',''],['letterSpacing','Межбуквенный интервал','px']];
function textValue(value, unit) {
  return value == null ? '—' : `${typeof value === 'number' ? Math.round(value * 100) / 100 : value}${unit && typeof value === 'number' ? ' ' + unit : ''}`;
}
function textStyleErrors(comparison) {
  if (comparison.status !== 'matched') return [];
  const errors = [];
  for (const [key,label] of textFields) {
    const different = comparison.figma.runs.some((run,index) => {
      const expected = run.style[key], actual = comparison.actual.runs[index]?.style[key];
      if (expected == null || actual == null) return false;
      if (typeof expected === 'number' && typeof actual === 'number') return Math.abs(expected - actual) >= .01;
      return String(expected).replace(/["']/g,'').split(',')[0].trim().toLowerCase() !==
        String(actual).replace(/["']/g,'').split(',')[0].trim().toLowerCase();
    });
    if (different) errors.push(label);
  }
  return errors;
}
function clippedTextRegion(rect, size) {
  if (!rect) return null;
  const x = Math.max(0, Math.round(rect.x)), y = Math.max(0, Math.round(rect.y));
  const right = Math.min(size[0], Math.round(rect.x + rect.width));
  const bottom = Math.min(size[1], Math.round(rect.y + rect.height));
  return right > x && bottom > y ? {x,y,width:right-x,height:bottom-y} : null;
}
function regionStyle(rect, size) {
  return `left:${rect.x / size[0] * 100}%;top:${rect.y / size[1] * 100}%;width:${rect.width / size[0] * 100}%;height:${rect.height / size[1] * 100}%`;
}
function visualDuplicatesText(region, textRegions) {
  const area = region.width * region.height;
  return !!area && textRegions.some(text => {
    if (area > text.width * text.height * 3) return false;
    const left = Math.max(region.x, text.x - 8), top = Math.max(region.y, text.y - 8);
    const right = Math.min(region.x + region.width, text.x + text.width + 8);
    const bottom = Math.min(region.y + region.height, text.y + text.height + 8);
    return Math.max(0,right-left) * Math.max(0,bottom-top) >= area * .8;
  });
}
function mergeTouchingVisualMapRegions(items) {
  const merged = items.map(item => ({...item, region:{...item.region}}));
  const touches = (a,b) => {
    const horizontalOverlap = Math.max(0, Math.min(a.x+a.width,b.x+b.width)-Math.max(a.x,b.x));
    const verticalOverlap = Math.max(0, Math.min(a.y+a.height,b.y+b.height)-Math.max(a.y,b.y));
    const horizontalTouch = a.x+a.width === b.x || b.x+b.width === a.x;
    const verticalTouch = a.y+a.height === b.y || b.y+b.height === a.y;
    return (horizontalTouch && verticalOverlap >= Math.min(a.height,b.height)/2) ||
      (verticalTouch && horizontalOverlap >= Math.min(a.width,b.width)/2);
  };
  for (let i=0; i<merged.length; i++) {
    if (merged[i].type !== 'visual') continue;
    for (let j=i+1; j<merged.length; j++) {
      if (merged[j].type !== 'visual' || !touches(merged[i].region,merged[j].region)) continue;
      const a=merged[i].region, b=merged[j].region;
      const x=Math.min(a.x,b.x), y=Math.min(a.y,b.y);
      merged[i].region={x,y,width:Math.max(a.x+a.width,b.x+b.width)-x,
        height:Math.max(a.y+a.height,b.y+b.height)-y};
      merged.splice(j,1);
      i=-1;
      break;
    }
  }
  return merged;
}
function textRows(expected, actual) {
  return textFields.map(([key,label,unit]) => {
    const figma = expected?.[key], implementation = actual?.[key];
    const unavailable = figma == null || implementation == null;
    const numeric = typeof figma === 'number' && typeof implementation === 'number';
    const delta = numeric ? Math.round((implementation - figma) * 100) / 100 : null;
    const same = !unavailable && (numeric ? Math.abs(delta) < .01 : String(figma).replace(/["']/g,'').split(',')[0].trim().toLowerCase() === String(implementation).replace(/["']/g,'').split(',')[0].trim().toLowerCase());
    const difference = unavailable ? 'Нет данных' : numeric ? (same ? '0' : `${delta > 0 ? '+' : '−'}${Math.abs(delta)}`) + (unit ? ` ${unit}` : '') : same ? 'Совпадает' : 'Отличается';
    return `<tr class="${unavailable || same ? '' : 'text-mismatch'}"><th scope="row">${label}</th><td>${escapeHtml(textValue(figma,unit))}</td><td>${escapeHtml(textValue(implementation,unit))}</td><td>${escapeHtml(difference)}</td></tr>`;
  }).join('');
}
function textCard(comparison, index) {
  const heading = comparison.figma?.name || comparison.binding.nodeId;
  const errors = textStyleErrors(comparison);
  const details = comparison.status === 'matched'
    ? comparison.figma.runs.map((run, runIndex) => `<section class="text-run"><h4>Участок ${runIndex + 1}: <q>${escapeHtml(run.text)}</q></h4><div class="text-table-scroll"><table><thead><tr><th>Параметр</th><th>Figma</th><th>Реализация</th><th>Разница</th></tr></thead><tbody>${textRows(run.style, comparison.actual.runs[runIndex].style)}</tbody></table></div></section>`).join('')
    : `<p class="text-unmatched">${escapeHtml(comparison.reason)}</p>`;
  const source = comparison.binding.method === 'automatic' ? 'Найдено автоматически по тексту' : `<code>${escapeHtml(comparison.binding.nodeId)}</code> ↔ <code>${escapeHtml(comparison.binding.selector)}</code>`;
  return `<article class="text-card"><div class="text-card-head"><div><h3>Параметры текста · ${escapeHtml(heading)}</h3><p>${source}</p>${errors.length ? `<p class="text-error-label">${icon('text',8)} Ошибка текста: ${escapeHtml(errors.join(', '))}</p>` : ''}</div><button type="button" class="text-copy" data-copy-text="${index}" ${comparison.figma?.runs?.length ? '' : 'disabled'}>Копировать значения Figma</button></div>${details}</article>`;
}
function textHighlight(rect, size, hasError = false) {
  if (!rect || !size?.[0] || !size?.[1]) return '';
  return `<span class="text-highlight${hasError ? ' is-error' : ''}" style="left:${rect.x / size[0] * 100}%;top:${rect.y / size[1] * 100}%;width:${rect.width / size[0] * 100}%;height:${rect.height / size[1] * 100}%" aria-hidden="true"></span>`;
}
function renderVariant() {
  const variant = state.variant;
  if (!measurementsEnabled && state.mode === 'measure') { state.mode = 'diff'; renderModeNav(); }
  if (state.mode === 'measure') { renderMeasurements(variant, renderVariant); return; }
  const comparisons = variant.textComparisons || [];
  const selected = comparisons[state.selectedText];
  const selectedHasTextError = !!selected && textStyleErrors(selected).length > 0;
  const textErrors = comparisons.flatMap((comparison,index) => {
    const errors = textStyleErrors(comparison);
    const region = errors.length && clippedTextRegion(comparison.actual?.rect,variant.size);
    return region ? [{type:'text',region,textComparisonIndex:index,errors}] : [];
  });
  const markedText = new Set((variant.findings || []).filter(item => item.type === 'text').map(item => item.textComparisonIndex));
  const mapRegions = mergeTouchingVisualMapRegions([...(variant.findings || []).filter(item => item.type !== 'visual' ||
    !visualDuplicatesText(item.region,textErrors.map(error => error.region))),
    ...textErrors.filter(item => !markedText.has(item.textComparisonIndex))]);
  const diffOverlays = mapRegions.map(item => `<span class="diff-region" style="${regionStyle(item.region,variant.size)}" aria-hidden="true"></span>`).join('') +
    textErrors.map(item => `<span class="text-error-badge" style="left:${item.region.x / variant.size[0] * 100}%;top:${item.region.y / variant.size[1] * 100}%" aria-hidden="true">${icon('text',8)}</span>`).join('');
  let images = '';
  if (state.mode === 'side') {
    images = `<div class="images ${variant.size[0] <= 393 ? 'mobile-images' : ''}" style="--image-width:${variant.size[0]}px"><div class="image-box"><h3>Макет Figma</h3><div class="image-scroll" data-scroll><div class="text-image-layer"><img src="${escapeHtml(variant.referenceUrl)}" alt="Макет Figma">${textHighlight(selected?.figma?.rect,variant.size,selectedHasTextError)}</div></div></div><div class="image-box"><h3>Реализация</h3><div class="image-scroll" data-scroll><div class="text-image-layer"><img src="${escapeHtml(variant.actualUrl)}" alt="Снимок реализации">${textHighlight(selected?.actual?.rect,variant.size,selectedHasTextError)}</div></div></div></div>`;
  } else {
    images = `<div class="comparison-stage" id="stage" style="--image-width:${variant.size[0]}px"><div class="stage-canvas ${state.mode === 'diff' ? 'clickable' : ''}" id="stageCanvas"><img src="${escapeHtml(variant.actualUrl)}" alt="Снимок реализации">${state.mode === 'overlay' ? `<img class="top-image" src="${escapeHtml(variant.referenceUrl)}" alt="Макет поверх реализации"><div class="overlay-divider" aria-hidden="true"></div><div class="overlay-handle" aria-hidden="true">${icon('transfer')}</div><input id="split" class="overlay-slider" type="range" min="0" max="100" value="50" aria-label="Положение линии сравнения">` : diffOverlays}</div></div>`;
  }
  const emptyText = variant.captureParameters?.source === 'upload'
    ? 'Загруженный PNG не содержит параметров текста. Для их сравнения укажите URL страницы реализации.'
    : variant.captureParameters?.autoTextCollected
      ? 'Не нашли однозначных совпадений текста. Повторяющиеся участки можно привязать в настройках проверки.'
      : 'В этом прогоне параметры DOM-текста не собирались. Нажмите «Повторить проверку»: при новом захвате сервис сопоставит видимый текст автоматически.';
  const cards = state.mode === 'side'
    ? `<section class="text-comparisons"><h2>Параметры текста</h2>${comparisons.length ? textCard(selected,state.selectedText) : `<p class="text-unmatched">${emptyText}</p>`}</section>`
    : '';
  $('variantReport').innerHTML = `<div class="report-panel">${images}${cards}${renderFindings(variant)}</div>`;
  bindFindingStatuses(variant);
  document.querySelectorAll('.text-image-layer').forEach((layer,side) => layer.onclick = event => {
    const box = layer.getBoundingClientRect();
    const x = (event.clientX - box.left) * variant.size[0] / box.width;
    const y = (event.clientY - box.top) * variant.size[1] / box.height;
    const index = comparisons.findIndex(item => {
      const rect = side === 0 ? item.figma?.rect : item.actual?.rect;
      return rect && x >= rect.x && x <= rect.x + rect.width && y >= rect.y && y <= rect.y + rect.height;
    });
    if (index >= 0) { state.selectedText = index; renderVariant(); }
  });
  const copy = document.querySelector('[data-copy-text]');
  if (copy) copy.onclick = async () => {
    const item = comparisons[Number(copy.dataset.copyText)];
    const lines = item.figma.runs.map((run,index) => `Участок ${index + 1}: ${run.text}\n${textFields.map(([key,label,unit]) => `${label}: ${textValue(run.style[key],unit)}`).join('\n')}`);
    await navigator.clipboard.writeText(lines.join('\n\n'));
    copy.textContent = 'Скопировано';
  };
  const split = $('split');
  if (split) {
    const canvas = $('stageCanvas');
    const updateSplit = value => { split.value = String(value); canvas.style.setProperty('--split', `${value}%`); };
    split.oninput = () => updateSplit(split.value);
    canvas.onpointerdown = event => {
      const move = pointer => {
        const rect = canvas.getBoundingClientRect();
        updateSplit(Math.max(0, Math.min(100, Math.round((pointer.clientX - rect.left) / rect.width * 100))));
      };
      move(event);
      canvas.setPointerCapture(event.pointerId);
      canvas.onpointermove = move;
      canvas.onpointerup = canvas.onpointercancel = () => { canvas.onpointermove = null; };
    };
  }
  const focusFinding = finding => {
    if (!finding) return;
    const region = finding.region;
    const textIndex = Number.isInteger(finding.textComparisonIndex) ? finding.textComparisonIndex : comparisons.findIndex(item => {
      const rect = item.figma?.rect || item.actual?.rect;
      return rect && rect.x < region.x + region.width && rect.x + rect.width > region.x &&
        rect.y < region.y + region.height && rect.y + rect.height > region.y;
    });
    if (textIndex >= 0) state.selectedText = textIndex;
    state.mode = 'side';
    renderModeNav();
    renderVariant();
    requestAnimationFrame(() => {
      const reference = document.querySelector('[data-scroll] img');
      const main = document.querySelector('.workspace main');
      if (!reference || !main) return;
      const scale = reference.getBoundingClientRect().width / variant.size[0];
      const top = reference.getBoundingClientRect().top - main.getBoundingClientRect().top;
      main.scrollTo({top:Math.max(0, main.scrollTop + top +
        (finding.region.y + finding.region.height / 2) * scale - main.clientHeight / 2), behavior:'smooth'});
    });
  };
  const canvas = $('stageCanvas');
  if (canvas && state.mode === 'diff') canvas.onclick = event => {
    const box = canvas.getBoundingClientRect();
    const x = (event.clientX - box.left) * variant.size[0] / box.width;
    const y = (event.clientY - box.top) * variant.size[1] / box.height;
    const hits = mapRegions.filter(({region:r}) => x >= r.x && x < r.x + r.width && y >= r.y && y < r.y + r.height);
    hits.sort((a,b) => (a.type === 'text' ? -1 : 0) - (b.type === 'text' ? -1 : 0) || a.region.width * a.region.height - b.region.width * b.region.height);
    focusFinding(hits[0]);
  };
}
