export const widths = [1440, 1024, 393];
export const measurementsEnabled = false;
export const state = { resolved: {}, sharedResolved: null, rowCache: {}, editConfig: null, editingConfigId: null, configId: null, runId: null, targetUrl: null, projectId: null, width: 1440, mode: 'diff', variant: null, selectedText: 0, selectedMeasure: null, secondMeasure: null, timer: null, runs: [], folders: [] };
export const $ = id => document.getElementById(id);
export const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
export const icon = (name, size = 20) => `<span class="icon icon-${size}" aria-hidden="true"><img src="/assets/icon-${name}.svg" alt=""></span>`;
export async function api(path, options = {}) {
  const response = await fetch(path, { credentials:'same-origin', headers: {'Content-Type':'application/json'}, ...options });
  let data;
  try { data = await response.json(); } catch { throw new Error('Сервер вернул некорректный ответ'); }
  if (!response.ok) { const error = new Error(data.error || `HTTP ${response.status}`); error.status = response.status; throw error; }
  return data;
}
export function showError(error) {
  const message = $('setupError');
  message.textContent = error.message || String(error);
  message.classList.remove('hidden');
  requestAnimationFrame(() => message.scrollIntoView({block:'nearest'}));
}
export function busy(button, active, text) { button.disabled = active; if (active) button.textContent = text; else button.innerHTML = button.dataset.label; }
export function individualMode() { return $('sizeModeToggle').getAttribute('aria-expanded') === 'true'; }
