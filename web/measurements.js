import {state, $, escapeHtml} from './core.js';
import {openEditDialog, retryWidth} from './setup.js';

function regionStyle(rect, size) {
  return `left:${rect.x / size[0] * 100}%;top:${rect.y / size[1] * 100}%;width:${rect.width / size[0] * 100}%;height:${rect.height / size[1] * 100}%`;
}

function measureNumber(value) { return value == null ? '—' : `${Math.round(value * 100) / 100} px`; }
function measureRow(label, figma, actual) {
  const delta = figma == null || actual == null ? null : Math.round((actual - figma) * 100) / 100;
  return `<tr class="${delta && Math.abs(delta) >= .01 ? 'text-mismatch' : ''}"><th scope="row">${escapeHtml(label)}</th><td>${measureNumber(figma)}</td><td>${measureNumber(actual)}</td><td>${delta == null ? '—' : delta === 0 ? '0 px' : `${delta > 0 ? '+' : '−'}${measureNumber(Math.abs(delta))}`}</td></tr>`;
}
function measureDistance(a,b) {
  if (!a || !b) return null;
  const horizontal = Math.max(0,b.x-a.x-a.width,a.x-b.x-b.width);
  const vertical = Math.max(0,b.y-a.y-a.height,a.y-b.y-b.height);
  return {horizontal,vertical};
}
function measureHighlight(rect, size, secondary=false) {
  if (!rect) return '';
  return `<span class="measure-highlight ${secondary ? 'secondary' : ''}" style="${regionStyle(rect,size)}" aria-hidden="true"></span>`;
}
function measureLine(a,b,size) {
  if (!a || !b) return '';
  const gap = measureDistance(a,b);
  const x1 = a.x+a.width/2, y1 = a.y+a.height/2, x2 = b.x+b.width/2, y2 = b.y+b.height/2;
  const label = gap.horizontal > 0 ? `Горизонталь ${measureNumber(gap.horizontal)}` : `Вертикаль ${measureNumber(gap.vertical)}`;
  return `<svg class="measure-lines" viewBox="0 0 ${size[0]} ${size[1]}" aria-hidden="true"><line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}"/><text x="${(x1+x2)/2}" y="${(y1+y2)/2-8}">${label}</text></svg>`;
}
function measurementView(variant) {
  const hasSnapshot = Object.hasOwn(variant, 'measurementNodes');
  const pairs = measurementItems(variant);
  const first = state.selectedMeasure && pairs.find(item => item.binding.nodeId === state.selectedMeasure);
  const second = state.secondMeasure && pairs.find(item => item.binding.nodeId === state.secondMeasure);
  const panel = (side) => {
    const rect = item => side === 'figma' ? item?.figma?.rect : item?.actual?.rect;
    const source = side === 'figma' ? variant.referenceUrl : variant.actualUrl;
    return `<div class="image-box"><h3>${side === 'figma' ? 'Макет Figma' : 'Реализация'}</h3><div class="image-scroll"><div class="text-image-layer ${hasSnapshot && pairs.length ? 'measure-image' : ''}" ${hasSnapshot && pairs.length ? `data-measure-side="${side}"` : ''}><img src="${escapeHtml(source)}" alt="${side === 'figma' ? 'Макет Figma' : 'Снимок реализации'}">${measureHighlight(rect(first),variant.size)}${measureHighlight(rect(second),variant.size,true)}${measureLine(rect(first),rect(second),variant.size)}</div></div></div>`;
  };
  let detail = '<p>Выберите элемент на макете или в списке. Затем выберите второй элемент для измерения расстояния.</p>';
  if (first) {
    const f = first.figma?.rect, a = first.actual?.rect;
    const rows = [['X','x'],['Y','y'],['Ширина','width'],['Высота','height']].map(([label,key]) => measureRow(label,f?.[key],a?.[key]));
    if (second) {
      const fd = measureDistance(f,second.figma?.rect), ad = measureDistance(a,second.actual?.rect);
      rows.push(measureRow('По горизонтали',fd?.horizontal,ad?.horizontal),measureRow('По вертикали',fd?.vertical,ad?.vertical));
    }
    detail = `<h3>${escapeHtml(first.figma?.name || first.binding.nodeId)}</h3><p><code>${escapeHtml(first.binding.nodeId)}</code> ↔ <code>${escapeHtml(first.binding.selector)}</code></p>${first.reason ? `<p class="text-unmatched">${escapeHtml(first.reason)}</p>` : ''}<div class="text-table-scroll"><table><thead><tr><th>Параметр</th><th>Figma</th><th>Реализация</th><th>Разница</th></tr></thead><tbody>${rows.join('')}</tbody></table></div>`;
    const auto = first.figma?.autoLayout;
    if (auto) detail += `<h4>Auto Layout · ${escapeHtml(auto.layoutMode)}</h4><div class="text-table-scroll"><table><tbody>${[['paddingTop','Сверху'],['paddingRight','Справа'],['paddingBottom','Снизу'],['paddingLeft','Слева'],['itemSpacing','Между дочерними элементами']].map(([key,label]) => auto[key] == null ? '' : `<tr><th>${label}</th><td>${measureNumber(auto[key])}</td></tr>`).join('')}</tbody></table></div>`;
    if (first.actual?.style) detail += `<h4>Вычисленные CSS-свойства</h4><p>${Object.entries(first.actual.style).map(([key,value]) => `${escapeHtml(key)}: ${measureNumber(value)}`).join(' · ')}</p><p>Фактические расстояния показаны отдельно от CSS-свойств.</p>`;
    detail += `<div class="measure-actions"><button type="button" class="text-copy" id="copyMeasure" ${f ? '' : 'disabled'}>Копировать значения Figma</button><button type="button" class="text-copy" id="editMeasure">Настроить привязку</button></div>`;
  }
  const list = pairs.map(item => `<button type="button" class="measure-item ${state.selectedMeasure === item.binding.nodeId || state.secondMeasure === item.binding.nodeId ? 'active' : ''}" data-measure-id="${escapeHtml(item.binding.nodeId)}">${escapeHtml(item.figma?.name || item.binding.nodeId)}${item.status !== 'matched' ? ' · без точной пары' : ''}</button>`).join('');
  const empty = !hasSnapshot ? `<p>Для этого прогона данные измерений не собирались. Координат элементов в нём нет, поэтому выбрать блок на снимке нельзя.</p><div class="measure-actions"><button type="button" class="text-copy" id="retryMeasure">Повторить проверку ${variant.width} px</button><button type="button" class="text-copy" id="editMeasure">Настроить привязку</button></div>`
    : !pairs.length ? '<p>В сохранённом снимке нет видимых узлов Figma для выбора.</p>' : '';
  return `<div class="report-panel"><div class="images ${variant.size[0] <= 393 ? 'mobile-images' : ''}" style="--image-width:${variant.size[0]}px">${panel('figma')}${panel('actual')}</div><section class="measure-panel"><h2>Измерения</h2>${list ? `<div class="measure-list">${list}</div>` : ''}${empty ? `<div class="text-card">${empty}</div>` : `<div class="text-card">${detail}</div>`}<p class="measure-note">Данные сохранены для этого прогона и размера. Разница = реализация − Figma.</p></section></div>`;
}
function measurementItems(variant) {
  const bound = variant.measurements || [];
  const ids = new Set(bound.map(item => item.binding.nodeId));
  return [...bound,...Object.values(variant.measurementNodes || {}).filter(node => !ids.has(node.nodeId)).map(node => ({binding:{nodeId:node.nodeId,selector:'—'},figma:node,actual:null,status:'unmatched',reason:'Привязка к DOM не настроена'}))];
}
export function renderMeasurements(variant, rerender) {
    $('variantReport').innerHTML = measurementView(variant);
    document.querySelectorAll('[data-measure-id]').forEach(button => button.onclick = () => {
      const id = button.dataset.measureId;
      if (!state.selectedMeasure || state.secondMeasure || state.selectedMeasure === id) { state.selectedMeasure = id; state.secondMeasure = null; }
      else state.secondMeasure = id;
      rerender();
    });
    document.querySelectorAll('[data-measure-side]').forEach(layer => layer.onclick = event => {
      const box = layer.getBoundingClientRect();
      const x = (event.clientX-box.left)*variant.size[0]/box.width, y = (event.clientY-box.top)*variant.size[1]/box.height;
      const side = layer.dataset.measureSide;
      const hits = measurementItems(variant).filter(item => { const r = side === 'figma' ? item.figma?.rect : item.actual?.rect; return r && x >= r.x && x <= r.x+r.width && y >= r.y && y <= r.y+r.height; });
      hits.sort((a,b) => a.figma.rect.width*a.figma.rect.height-b.figma.rect.width*b.figma.rect.height);
      if (hits.length) document.querySelector(`[data-measure-id="${CSS.escape(hits[0].binding.nodeId)}"]`)?.click();
    });
    const copy = $('copyMeasure'); if (copy) copy.onclick = async () => {
      const item = measurementItems(variant).find(entry => entry.binding.nodeId === state.selectedMeasure);
      const r = item?.figma?.rect; if (!r) return;
      await navigator.clipboard.writeText(`X: ${measureNumber(r.x)}\nY: ${measureNumber(r.y)}\nШирина: ${measureNumber(r.width)}\nВысота: ${measureNumber(r.height)}`);
      copy.textContent = 'Скопировано';
    };
    const edit = $('editMeasure'); if (edit) edit.onclick = openEditDialog;
    const retry = $('retryMeasure'); if (retry) retry.onclick = () => retryWidth(state.width);
}
