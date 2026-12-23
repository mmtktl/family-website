(() => {
  const root = document.querySelector('[data-shopping]');
  if (!root) return;
  const status = document.getElementById('shopping-status');
  let busy = false;
  root.addEventListener('submit', async event => {
    const form = event.target.closest('[data-shopping-toggle]');
    if (!form) return;
    event.preventDefault();
    if (busy) return;
    busy = true;
    const payload = new URLSearchParams(new FormData(form));
    const buttons = [...root.querySelectorAll('button')];
    buttons.forEach(button => { button.disabled = true; });
    status.textContent = 'Saving your list…';
    try {
      const response = await fetch(form.action, {method: 'POST', headers: {'Accept': 'application/json'}, body: payload});
      if (response.redirected) throw new Error('Your session expired. Sign in again to continue.');
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || 'Could not save this item. Please reload and try again.');
      form.classList.toggle('is-checked', result.checked);
      const button = form.querySelector('button');
      button.setAttribute('aria-checked', String(result.checked));
      button.setAttribute('aria-label', (result.checked ? 'Mark as still needed: ' : 'Mark as bought: ') + button.dataset.label);
      root.querySelectorAll('[name="revision"]').forEach(input => { input.value = result.revision; });
      root.querySelector('[data-remaining]').textContent = result.total - result.completed;
      root.querySelector('[data-completed]').textContent = result.completed;
      root.querySelector('[data-progress-label]').textContent = result.completed + ' / ' + result.total;
      document.getElementById('shopping-progress').value = result.completed;
      root.querySelectorAll('.shopping-category').forEach(section => {
        section.querySelector('[data-section-count]').textContent = section.querySelectorAll('.is-checked').length + ' / ' + section.querySelectorAll('[data-shopping-toggle]').length;
      });
      status.textContent = result.completed === result.total ? 'Everything is in the basket. Happy cooking!' : 'Saved for both of us.';
    } catch (error) {
      status.textContent = error instanceof TypeError ? 'Could not confirm the save. Reload the page before trying again.' : error.message;
    } finally {
      busy = false;
      buttons.forEach(button => { button.disabled = false; });
    }
  });
})();
