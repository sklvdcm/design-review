import {widths, state, $, escapeHtml, icon, api, showError, busy, individualMode} from './core.js';

export function setSourceMode(individual) {
  if (!individual && individualMode() && !$('sharedFigma').value) {
    const first = $('reviewRows').querySelector('.review-row');
    if (first) { $('sharedFigma').value = first.querySelector('.review-figma').value; $('sharedTarget').value = first.querySelector('.review-target').value; }
  }
  $('sizeModeToggle').setAttribute('aria-expanded', String(individual));
  $('sizeModeToggle').textContent = individual ? 'Использовать один контейнер Figma и URL' : 'Выбрать размеры и ссылки отдельно';
  $('sharedSource').classList.toggle('hidden', individual);
  $('individualSource').classList.toggle('hidden', !individual);
  if (individual && !$('sizePicker').children.length) renderSizePicker(widths.filter(width => state.editConfig?.variants?.[String(width)] || !state.editConfig), state.editConfig || {figmaUrl:$('sharedFigma').value, targetUrl:$('sharedTarget').value});
  $('setupError').classList.add('hidden');
}
function addScenarioStep(container, step = {}) {
  const row = document.createElement('div');
  row.className = 'scenario-step';
  row.innerHTML = `<select aria-label="Действие"><option value="waitFor">Дождаться элемента</option><option value="click">Нажать</option><option value="fill">Заполнить</option><option value="focus">Фокус</option></select><input aria-label="CSS-селектор" placeholder="CSS-селектор"><input aria-label="Тестовое значение" placeholder="Тестовое значение" class="scenario-value hidden"><button type="button" class="icon-button" aria-label="Удалить шаг">${icon('trash')}</button>`;
  row.querySelector('select').onchange = event => row.querySelector('.scenario-value').classList.toggle('hidden', event.target.value !== 'fill');
  row.querySelector('button').onclick = () => row.remove();
  row.querySelector('select').value = step.action || 'waitFor';
  row.querySelector('input').value = step.selector || '';
  row.querySelector('.scenario-value').value = step.value || '';
  row.querySelector('.scenario-value').classList.toggle('hidden', row.querySelector('select').value !== 'fill');
  container.append(row);
}
function selectedWidths() { return widths.filter(width => $('sizePicker').querySelector(`[data-size="${width}"]`).ariaPressed === 'true'); }
function renderSizePicker(selected = widths, config = {}) {
  $('sizePicker').innerHTML = widths.map(width => `<button type="button" data-size="${width}" aria-pressed="${selected.includes(width)}">${icon(width === 1440 ? 'monitor' : width === 1024 ? 'tablet' : 'smartphone',16)}${width}</button>`).join('');
  $('sizePicker').querySelectorAll('[data-size]').forEach(button => button.onclick = () => {
    button.setAttribute('aria-pressed', button.getAttribute('aria-pressed') !== 'true'); renderReviewRows();
  });
  renderReviewRows(config);
}
function renderReviewRows(config = {}) {
  const previous = Object.fromEntries([...$('reviewRows').querySelectorAll('.review-row')].map(row => [row.dataset.width, row]));
  Object.assign(state.rowCache, previous);
  $('reviewRows').replaceChildren();
  for (const width of selectedWidths()) {
    const saved = config.variants?.[String(width)] || {};
    const row = state.rowCache[width] || document.createElement('section');
    if (!state.rowCache[width]) {
      row.className = 'review-row'; row.dataset.width = String(width);
      row.innerHTML = `<div class="review-row-main"><span class="review-device">${icon(width === 1440 ? 'monitor' : width === 1024 ? 'tablet' : 'smartphone',20)}${width}</span><label>Макет Figma<input class="review-figma" type="url" placeholder="Ссылка на фрейм или секцию Figma"></label><span class="review-arrow">→</span><label>Реализация<input class="review-target" type="url" placeholder="URL страницы"></label></div><div class="review-upload"><label>Или загрузить PNG снимок с компьютера<input class="review-file" type="file" accept="image/png"></label><span class="upload-state"></span><button type="button" class="clear-upload hidden">Убрать снимок</button></div><div class="candidate-field hidden"><label>Фрейм для сравнения<select class="review-node"></select></label></div><details class="review-advanced"><summary>Область, исключения, привязки и состояние экрана</summary><div class="review-advanced-fields"><label>Ширина снимка<input class="review-viewport" type="number" min="200" max="4000" value="${width}"></label><label>Область сравнения (x, y, ширина, высота)<input class="review-crop" placeholder="Весь фрейм"></label><label>Исключения, по одному прямоугольнику на строку<textarea class="review-exclusions" placeholder="x, y, ширина, высота"></textarea></label><label>Привязки текста и элементов: ID узла Figma | CSS-селектор<textarea class="review-bindings" placeholder="12:34 | [data-review-id=title]"></textarea></label><div class="scenario-head"><span>Шаги открытия состояния</span><button type="button" class="add-row-step icon-button" aria-label="Добавить шаг">${icon('add')}</button></div><div class="row-scenarios"></div></div></details>`;
      row.querySelector('.add-row-step').onclick = () => addScenarioStep(row.querySelector('.row-scenarios'));
      row.querySelector('.review-figma').oninput = () => { delete state.resolved[width]; row.querySelector('.candidate-field').classList.add('hidden'); };
      row.querySelector('.review-file').onchange = () => { row.dataset.screenshotId = ''; row.querySelector('.upload-state').textContent = row.querySelector('.review-file').files[0]?.name || ''; row.querySelector('.clear-upload').classList.toggle('hidden', !row.querySelector('.review-file').files.length); };
      row.querySelector('.clear-upload').onclick = () => { row.dataset.screenshotId = ''; row.querySelector('.review-file').value = ''; row.querySelector('.upload-state').textContent = ''; row.querySelector('.clear-upload').classList.add('hidden'); };
      row.querySelector('.review-target').oninput = () => { if (row.querySelector('.review-target').value.trim()) row.querySelector('.clear-upload').click(); };
      row.querySelector('.review-figma').value = saved.figmaUrl || config.figmaUrl || '';
      row.querySelector('.review-target').value = saved.targetUrl || config.targetUrl || '';
      row.querySelector('.review-viewport').value = saved.viewportWidth || width;
      row.querySelector('.review-crop').value = saved.crop ? [saved.crop.x,saved.crop.y,saved.crop.width,saved.crop.height].join(', ') : '';
      row.querySelector('.review-exclusions').value = (saved.exclusions || []).map(r => [r.x,r.y,r.width,r.height].join(', ')).join('\n');
      (saved.scenario || config.scenario || []).forEach(step => addScenarioStep(row.querySelector('.row-scenarios'),step));
      row.dataset.bindings = JSON.stringify(saved.bindings || []);
      row.querySelector('.review-bindings').value = (saved.bindings || []).map(binding => `${binding.nodeId} | ${binding.selector}`).join('\n');
      if (saved.screenshotId) { row.dataset.screenshotId = saved.screenshotId; row.querySelector('.upload-state').textContent = 'Снимок сохранён'; row.querySelector('.clear-upload').classList.remove('hidden'); }
      if (saved.nodeId) state.resolved[width] = {url:row.querySelector('.review-figma').value, nodeId:saved.nodeId};
    }
    state.rowCache[width] = row;
    $('reviewRows').append(row);
  }
}
function parseRects(value) {
  return value.trim().split('\n').filter(Boolean).map(line => {
    const numbers = line.split(',').map(part => Number(part.trim()));
    if (numbers.length !== 4 || numbers.some(number => !Number.isInteger(number))) throw new Error('Прямоугольник задаётся четырьмя целыми числами через запятую');
    return {x:numbers[0],y:numbers[1],width:numbers[2],height:numbers[3]};
  });
}
function buildConfig() {
  const variants = {};
  for (const width of widths) {
    const row = $('reviewRows').querySelector(`[data-width="${width}"]`);
    if (!row) { variants[String(width)] = null; continue; }
    const nodeId = row.querySelector('.review-node').value || state.resolved[width]?.nodeId;
    if (!nodeId) throw new Error(`Выберите фрейм для размера ${width}`);
    const crop = parseRects(row.querySelector('.review-crop').value);
    const scenario = [...row.querySelectorAll('.scenario-step')].map(step => {
      const action = step.querySelector('select').value, selector = step.querySelector('input').value.trim();
      if (!selector) throw new Error(`Укажите CSS-селектор шага для ${width}`);
      return action === 'fill' ? {action,selector,value:step.querySelector('.scenario-value').value} : {action,selector};
    });
    variants[String(width)] = {nodeId, figmaUrl:row.querySelector('.review-figma').value.trim(),
      targetUrl:row.querySelector('.review-target').value.trim() || null,
      screenshotId:row.dataset.screenshotId || null,
      viewportWidth:Number(row.querySelector('.review-viewport').value),
      crop:crop[0] || null, exclusions:parseRects(row.querySelector('.review-exclusions').value),
      scenario, bindings:row.querySelector('.review-bindings').value.split('\n').map(line => line.trim()).filter(Boolean).map(line => {
        const divider = line.indexOf('|');
        if (divider < 0) throw new Error(`Привязка для ${width}: укажите ID узла и селектор через |`);
        return {nodeId:line.slice(0,divider).trim().replace('-', ':'), selector:line.slice(divider+1).trim()};
      })};
  }
  return {projectId:state.projectId || 'default', buildId:$('buildId').value.trim(), variants};
}
async function prepareIndividualConfig() {
  if (!selectedWidths().length) throw new Error('Включите хотя бы один размер');
  let ambiguous = false;
  for (const row of $('reviewRows').querySelectorAll('.review-row')) {
    const width = Number(row.dataset.width), figmaUrl = row.querySelector('.review-figma').value.trim();
    const targetUrl = row.querySelector('.review-target').value.trim(), file = row.querySelector('.review-file').files[0];
    if (!figmaUrl || (!targetUrl && !file && !row.dataset.screenshotId)) throw new Error(`Добавьте макет и URL реализации или PNG для ${width}`);
    if (file && !row.dataset.screenshotId) {
      const response = await fetch('/api/review-uploads', {method:'POST', credentials:'same-origin', headers:{'Content-Type':'image/png','X-Review-Project':state.projectId || 'default'}, body:file});
      const result = await response.json();
      if (!response.ok) throw new Error(result.error);
      row.dataset.screenshotId = result.id;
      row.querySelector('.upload-state').textContent = 'Снимок загружен';
    }
    if (state.resolved[width]?.url === figmaUrl && state.resolved[width]?.nodeId) continue;
    const found = await api('/api/review-configs/resolve', {method:'POST', body:JSON.stringify({projectId:state.projectId || 'default',figmaUrl})});
    const variant = found.variants[String(width)];
    if (!variant.candidates.length) throw new Error(`В макете не найден фрейм шириной ${width} px`);
    const select = row.querySelector('.review-node');
    select.innerHTML = variant.candidates.map(item => `<option value="${escapeHtml(item.nodeId)}">${escapeHtml(item.name || item.nodeId)} · ${Math.round(item.width)} px</option>`).join('');
    select.onchange = () => { state.resolved[width] = {url:figmaUrl,nodeId:select.value}; };
    row.querySelector('.candidate-field').classList.toggle('hidden',variant.candidates.length === 1);
    if (variant.candidates.length > 1) { select.insertAdjacentHTML('afterbegin','<option value="" selected>Выберите фрейм</option>'); state.resolved[width] = {url:figmaUrl,nodeId:null}; ambiguous = true; }
    else state.resolved[width] = {url:figmaUrl,nodeId:variant.selectedNodeId};
  }
  if (ambiguous) throw new Error('Для одного из размеров найдено несколько фреймов. Выберите нужный и запустите проверку.');
  return buildConfig();
}
async function prepareSharedConfig() {
  const figmaUrl = $('sharedFigma').value.trim(), targetUrl = $('sharedTarget').value.trim();
  if (!figmaUrl || !targetUrl) throw new Error('Укажите контейнер Figma и URL реализации');
  if (state.sharedResolved?.url !== figmaUrl) {
    const found = await api('/api/review-configs/resolve', {method:'POST', body:JSON.stringify({projectId:state.projectId || 'default',figmaUrl})});
    state.sharedResolved = {url:figmaUrl, variants:found.variants};
    $('sharedCandidates').innerHTML = widths.filter(width => found.variants[String(width)].candidates.length > 1).map(width =>
      `<label>Фрейм ${width}<select data-shared-size="${width}"><option value="">Выберите фрейм</option>${found.variants[String(width)].candidates.map(item => `<option value="${escapeHtml(item.nodeId)}" ${state.editConfig?.figmaUrl === figmaUrl && state.editConfig.variants[String(width)]?.nodeId === item.nodeId ? 'selected' : ''}>${escapeHtml(item.name || item.nodeId)} · ${Math.round(item.width)} px</option>`).join('')}</select></label>`).join('');
    $('sharedCandidates').classList.toggle('hidden', !$('sharedCandidates').children.length);
  }
  const variants = {};
  for (const width of widths) {
    const option = state.sharedResolved.variants[String(width)];
    const candidates = option?.candidates || [];
    if (!candidates.length) { variants[String(width)] = null; continue; }
    const selected = candidates.length === 1 ? candidates[0].nodeId : $('sharedCandidates').querySelector(`[data-shared-size="${width}"]`)?.value;
    if (!selected) throw new Error(`Выберите фрейм для размера ${width}`);
    const saved = state.editConfig?.figmaUrl === figmaUrl ? state.editConfig.variants[String(width)] : null;
    const previous = saved?.nodeId === selected ? saved : null;
    variants[String(width)] = {...(previous || {}), nodeId:selected, figmaUrl, targetUrl,
      screenshotId:null, viewportWidth:previous?.viewportWidth || width};
  }
  if (!Object.values(variants).some(Boolean)) throw new Error('В контейнере Figma не найдены фреймы 1440, 1024 или 393 px');
  return {projectId:state.projectId || 'default', figmaUrl, targetUrl, buildId:$('buildId').value.trim(), variants};
}
export async function prepareConfig() { return individualMode() ? prepareIndividualConfig() : prepareSharedConfig(); }
export async function resolveDesign() {
  $('setupError').classList.add('hidden');
  const button = $('resolveBtn'); busy(button, true, 'Проверяем размеры…');
  try {
    const config = await prepareConfig();
    busy(button, true, 'Запускаем проверку…');
    await startRun(config);
  } catch (error) { showError(error); } finally { busy(button, false); }
}
async function startRun(payload) {
  const config = await api(state.editingConfigId ? `/api/review-configs/${state.editingConfigId}` : '/api/review-configs',
    {method:state.editingConfigId ? 'PATCH' : 'POST',body:JSON.stringify(payload)});
  state.configId = config.id;
  const run = await api(`/api/review-configs/${config.id}/runs`, {method:'POST',body:'{}'});
  window.location.href = `/runs/${run.id}`;
}

export async function openEditDialog() {
  try {
    const config = await api(`/api/review-configs/${state.configId}`);
    state.editingConfigId = config.id; state.editConfig = config; state.resolved = {}; state.sharedResolved = null; state.rowCache = {};
    $('dialogTitle').textContent = 'Настройки проверки';
    state.projectId = config.projectId;
    $('sharedFigma').value = config.figmaUrl || '';
    $('sharedTarget').value = config.targetUrl || '';
    $('sharedCandidates').replaceChildren(); $('sharedCandidates').classList.add('hidden');
    $('buildId').value = config.buildId || '';
    $('saveSettingsBtn').classList.remove('hidden');
    $('reviewRows').replaceChildren(); $('sizePicker').replaceChildren();
    setSourceMode(!config.figmaUrl || !config.targetUrl);
    $('setupError').classList.add('hidden');
    $('reviewDialog').classList.remove('hidden');
  } catch (error) { alert(error.message); }
}

export async function retryWidth(width) {
  try {
    const run = await api(`/api/review-configs/${state.configId}/runs`, {method:'POST',body:JSON.stringify({widths:[width]})});
    location.href = `/runs/${run.id}`;
  } catch (error) { alert(error.message); }
}
