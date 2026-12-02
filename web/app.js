import {state, $, escapeHtml, icon, api, showError, individualMode} from './core.js';
import {setSourceMode, prepareConfig, resolveDesign, openEditDialog} from './setup.js';
import {loadRun} from './report.js';

async function showApp() {
  $('sidebar').classList.remove('hidden');
  const projects = await api('/api/projects');
  state.projectId = projects.projects.find(project => project.id === 'default')?.id || projects.projects[0]?.id || 'default';
  const match = location.pathname.match(/^\/runs\/([a-f0-9]{32})$/);
  if (match) {
    state.runId = match[1]; $('report').classList.remove('hidden');
    loadRun(); state.timer = setInterval(loadRun, 2500);
  } else $('setup').classList.remove('hidden');
  refreshSidebar();
}
async function refreshSidebar() {
  try {
    const [runs, folders] = await Promise.all([api('/api/review-runs'), api('/api/review-folders')]);
    state.runs = runs.runs; state.nextRunCursor = runs.nextCursor; state.folders = folders.folders;
    renderSidebar();
  } catch (error) { $('recentRuns').textContent = error.message; }
}
function renderSidebar() {
  const query = $('runSearch').value.trim().toLocaleLowerCase('ru-RU');
  const item = run => `<div class="sidebar-row"><a class="recent-run ${run.id === state.runId ? 'current' : ''}" href="/runs/${run.id}">${escapeHtml(run.title)}</a><details class="row-menu"><summary aria-label="Управление проверкой ${escapeHtml(run.title)}">${icon('settings',16)}</summary><div class="menu-popover"><button data-run-action="rerun" data-id="${run.id}">${icon('refresh',16)}Повторить проверку</button><button data-run-action="rename" data-id="${run.id}">${icon('edit',16)}Переименовать</button><details class="move-menu"><summary>${icon('move',16)}Переместить в папку</summary><div class="move-options"><button data-run-action="move" data-id="${run.id}" data-folder-id="">Убрать из папки</button>${state.folders.filter(folder => folder.projectId === run.projectId).map(folder => `<button data-run-action="move" data-id="${run.id}" data-folder-id="${folder.id}">${escapeHtml(folder.name)}</button>`).join('')}</div></details><button data-run-action="delete" data-id="${run.id}">${icon('delete',16)}Удалить</button></div></details></div>`;
  const visible = state.runs.filter(run => !query || run.title.toLocaleLowerCase('ru-RU').includes(query));
  const root = visible.filter(run => !run.folderId);
  const folders = state.folders.map(folder => {
    const children = visible.filter(run => run.folderId === folder.id);
    if (query && !children.length && !folder.name.toLocaleLowerCase('ru-RU').includes(query)) return '';
    return `<div class="folder-group"><div class="sidebar-row"><button type="button" class="folder-label" aria-expanded="true">${icon('chevron-down',16)}${escapeHtml(folder.name)}</button><details class="row-menu"><summary aria-label="Управление папкой ${escapeHtml(folder.name)}">${icon('settings',16)}</summary><div class="menu-popover"><button data-folder-action="rename" data-id="${folder.id}">${icon('edit',16)}Переименовать</button><button data-folder-action="delete" data-id="${folder.id}">${icon('delete',16)}Удалить папку</button></div></details></div><div class="folder-children">${children.map(item).join('')}</div></div>`;
  }).join('');
  $('recentRuns').innerHTML = `${folders}${root.length ? `<div class="unfiled-runs ${folders ? 'with-divider' : ''}">${root.map(item).join('')}</div>` : ''}${state.nextRunCursor ? '<button type="button" class="workspace-button" id="loadMoreRuns">Показать ещё</button>' : ''}`;
  const loadMore = $('loadMoreRuns');
  if (loadMore) loadMore.onclick = async () => {
    loadMore.disabled = true;
    try {
      const page = await api(`/api/review-runs?before=${encodeURIComponent(state.nextRunCursor)}`);
      state.runs.push(...page.runs);
      state.nextRunCursor = page.nextCursor;
      renderSidebar();
    } catch (error) { loadMore.disabled = false; loadMore.textContent = error.message; }
  };
  $('recentRuns').querySelectorAll('.folder-label').forEach(button => button.onclick = () => {
    const children = button.closest('.folder-group').querySelector('.folder-children');
    children.classList.toggle('hidden');
    button.setAttribute('aria-expanded', !children.classList.contains('hidden'));
    button.querySelector('img').src = `/assets/icon-chevron-${children.classList.contains('hidden') ? 'up' : 'down'}.svg`;
  });
  const positionMenu = menu => {
    if (!menu.open) return;
    const anchor = menu.querySelector(':scope > summary').getBoundingClientRect();
    const popover = menu.querySelector(':scope > .menu-popover');
    const top = anchor.bottom + popover.offsetHeight + 8 > window.innerHeight
      ? Math.max(8, anchor.top - popover.offsetHeight + 4) : anchor.bottom - 4;
    popover.style.top = `${top}px`;
    popover.style.left = `${Math.max(8, Math.min(anchor.left - 12, window.innerWidth - popover.offsetWidth - 8))}px`;
  };
  $('recentRuns').querySelectorAll('.row-menu').forEach(menu => {
    menu.addEventListener('toggle', () => {
      if (!menu.open) return;
      $('recentRuns').querySelectorAll('.row-menu').forEach(other => { if (other !== menu) other.open = false; });
      positionMenu(menu);
    });
    menu.querySelector('.move-menu')?.addEventListener('toggle', () => positionMenu(menu));
  });
  $('sidebar').querySelector('.sidebar-list').onscroll = () =>
    $('recentRuns').querySelectorAll('.row-menu[open]').forEach(menu => { menu.open = false; });
}
async function manageRun(action, id, folderId) {
  const run = state.runs.find(item => item.id === id);
  if (!run) return;
  if (action === 'rerun') {
    const details = await api(`/api/review-runs/${id}`);
    const next = await api(`/api/review-configs/${details.configId}/runs`, {method:'POST'});
    location.href = `/runs/${next.id}`; return;
  }
  let data;
  if (action === 'rename') {
    const title = prompt('Название проверки', run.title);
    if (title === null) return;
    data = {title};
  } else if (action === 'move') {
    data = {folderId:folderId || null};
  } else if (action === 'delete') {
    if (!confirm('Удалить проверку из списка?')) return;
    data = {deleted:true};
  }
  await api(`/api/review-runs/${id}/metadata`, {method:'PATCH', body:JSON.stringify(data)});
  if (action === 'delete' && id === state.runId) { location.href = '/'; return; }
  refreshSidebar();
}
async function manageFolder(action, id) {
  const folder = state.folders.find(item => item.id === id);
  if (!folder) return;
  if (action === 'rename') {
    const name = prompt('Название папки', folder.name);
    if (name === null) return;
    await api(`/api/review-folders/${id}`, {method:'PATCH', body:JSON.stringify({name})});
  } else if (action === 'delete') {
    if (!confirm('Удалить папку? Проверки останутся без папки.')) return;
    await api(`/api/review-folders/${id}`, {method:'DELETE'});
  }
  refreshSidebar();
}
async function createFolder() {
  const button = $('createFolder'); button.disabled = true;
  $('folderError').classList.add('hidden');
  try {
    await api('/api/review-folders', {method:'POST', body:JSON.stringify({
      projectId: state.projectId || 'default', name:$('folderName').value})});
    $('folderName').value = ''; $('folderDialog').classList.add('hidden');
    refreshSidebar();
  } catch (error) { $('folderError').textContent = error.message; $('folderError').classList.remove('hidden'); }
  finally { button.disabled = false; }
}
function openReviewDialog() {
  state.editingConfigId = null; state.editConfig = null; state.resolved = {}; state.sharedResolved = null; state.rowCache = {};
  $('dialogTitle').textContent = 'Новая проверка';
  $('sharedFigma').value = ''; $('sharedTarget').value = '';
  $('sharedCandidates').replaceChildren(); $('sharedCandidates').classList.add('hidden');
  $('buildId').value = '';
  $('saveSettingsBtn').classList.add('hidden');
  $('reviewRows').replaceChildren(); $('sizePicker').replaceChildren(); setSourceMode(false);
  $('setupError').classList.add('hidden');
  $('reviewDialog').classList.remove('hidden');
  $('sharedFigma').focus();
}
function closeReviewDialog() { $('reviewDialog').classList.add('hidden'); }
document.addEventListener('DOMContentLoaded', () => {
  document.querySelectorAll('[data-clear]').forEach(button => {
    button.onclick = () => {
      const input = $(button.dataset.clear);
      input.value = '';
      input.dispatchEvent(new Event('input', {bubbles: true}));
      input.focus();
    };
  });
  $('resolveBtn').dataset.label = $('resolveBtn').innerHTML;
  $('resolveBtn').onclick = resolveDesign;
  $('saveSettingsBtn').onclick = async () => {
    const button = $('saveSettingsBtn'); button.disabled = true;
    try {
      const payload = await prepareConfig();
      await api(`/api/review-configs/${state.editingConfigId}`, {method:'PATCH',body:JSON.stringify(payload)});
      closeReviewDialog();
    } catch (error) { showError(error); } finally { button.disabled = false; }
  };
  $('editReviewBtn').onclick = openEditDialog;
  $('sizeModeToggle').onclick = () => setSourceMode(!individualMode());
  $('sharedFigma').oninput = () => { state.sharedResolved = null; $('sharedCandidates').replaceChildren(); $('sharedCandidates').classList.add('hidden'); };
  $('rerunReviewBtn').onclick = async () => {
    try { const run = await api(`/api/review-configs/${state.configId}/runs`, {method:'POST',body:'{}'}); location.href = `/runs/${run.id}`; }
    catch (error) { alert(error.message); }
  };
  $('newReviewBtn').onclick = openReviewDialog;
  $('emptyReviewBtn').onclick = openReviewDialog;
  $('newFolderBtn').onclick = () => { $('folderDialog').classList.remove('hidden'); $('folderName').focus(); };
  $('closeFolder').onclick = () => $('folderDialog').classList.add('hidden');
  $('createFolder').onclick = createFolder;
  $('folderDialog').onclick = event => { if (event.target === $('folderDialog')) $('folderDialog').classList.add('hidden'); };
  $('searchBtn').onclick = () => { $('searchField').classList.toggle('hidden'); $('runSearch').focus(); };
  $('runSearch').oninput = renderSidebar;
  $('recentRuns').onclick = event => {
    const target = event.target.closest('[data-run-action], [data-folder-action]');
    if (!target) return;
    (target.dataset.runAction ? manageRun(target.dataset.runAction, target.dataset.id, target.dataset.folderId) :
      manageFolder(target.dataset.folderAction, target.dataset.id)).catch(error => alert(error.message));
  };
  document.addEventListener('pointerdown', event => {
    if (event.target.closest('.row-menu')) return;
    $('recentRuns').querySelectorAll('.row-menu[open]').forEach(menu => { menu.open = false; });
  });
  $('closeDialog').onclick = closeReviewDialog;
  $('reviewDialog').onclick = event => { if (event.target === $('reviewDialog')) closeReviewDialog(); };
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    $('recentRuns').querySelectorAll('.row-menu[open]').forEach(menu => { menu.open = false; });
    closeReviewDialog(); $('folderDialog').classList.add('hidden');
  });
  showApp().catch(error => {
    $('setup').classList.remove('hidden');
    $('appError').textContent = error.message;
    $('appError').classList.remove('hidden');
  });
});
