// Briefly mark real changes between visits in the same browser session.
// The server remains the source of truth for every count and decision.
(() => {
  const workspace = document.querySelector('.decision-workspace');
  if (workspace) {
    const rows = [...workspace.querySelectorAll('[data-case-target]')];
    const panels = [...workspace.querySelectorAll('[data-case-panel]')];
    const selectCase = (id, moveFocus = false) => {
      const selected = panels.find((panel) => panel.id === id);
      if (!selected) return;
      panels.forEach((panel) => { panel.hidden = panel !== selected; });
      rows.forEach((row) => row.setAttribute('aria-current', String(row.dataset.caseTarget === id)));
      try { sessionStorage.setItem('blanket-selected-case', id); } catch { /* Storage can be disabled. */ }
      workspace.classList.remove('queue-open');
      if (moveFocus) {
        const heading = selected.querySelector('h2');
        if (heading) { heading.tabIndex = -1; heading.focus(); }
      }
    };
    document.documentElement.classList.add('has-js');
    let previousCase = null;
    try { previousCase = sessionStorage.getItem('blanket-selected-case'); } catch { /* Storage can be disabled. */ }
    selectCase(rows.find((row) => row.dataset.caseTarget === previousCase)?.dataset.caseTarget || rows.find((row) => row.getAttribute('aria-current') === 'true')?.dataset.caseTarget || rows[0]?.dataset.caseTarget);
    rows.forEach((row) => row.addEventListener('click', (event) => {
      event.preventDefault();
      selectCase(row.dataset.caseTarget, true);
    }));
    workspace.querySelector('.case-back')?.addEventListener('click', () => {
      workspace.classList.add('queue-open');
      workspace.querySelector('#queue-title')?.focus();
    });
  }

  const openView = (hash) => {
    const target = hash && document.getElementById(hash.slice(1));
    if (target && target.tagName === 'DETAILS') target.open = true;
  };
  openView(window.location.hash);
  document.querySelectorAll('.workspace-nav a, a[data-view-link]').forEach((link) => {
    link.addEventListener('click', () => {
      openView(link.hash);
      document.querySelectorAll('.workspace-nav a').forEach((item) => item.classList.remove('current'));
      const active = document.querySelector(`.workspace-nav a[href="${link.hash}"]`);
      if (active) active.classList.add('current');
    });
  });

  document.querySelectorAll('.conditional-reason').forEach((wrapper) => {
    const quantity = document.getElementById(wrapper.dataset.quantitySource);
    const reason = wrapper.querySelector('input[name="reason"]');
    if (!quantity || !reason) return;
    const update = () => {
      const isShort = quantity.value !== '' && Number(quantity.value) < Number(quantity.max);
      wrapper.hidden = !isShort;
      reason.required = isShort;
    };
    quantity.addEventListener('input', update);
    update();
  });

  document.querySelectorAll('[data-drive-form]').forEach((form) => {
    const name = form.elements.namedItem('name');
    const point = form.elements.namedItem('point_name');
    const previewName = form.querySelector('[data-drive-preview-name]');
    const previewPoint = form.querySelector('[data-drive-preview-point]');
    const button = form.querySelector('button[type="submit"]');
    const update = () => {
      previewName.textContent = name.value.trim() || 'Your drive name';
      previewPoint.textContent = point.value.trim() || 'your first collection point';
    };
    [name, point].forEach((field) => field.addEventListener('input', () => {
      field.setCustomValidity('');
      update();
    }));
    form.addEventListener('submit', (event) => {
      for (const [field, message] of [[name, 'Enter a drive name.'], [point, 'Enter a collection point name.']]) {
        if (!field.value.trim()) field.setCustomValidity(message);
      }
      if (!form.reportValidity()) {
        event.preventDefault();
        form.querySelector(':invalid')?.focus();
        return;
      }
      if (form.dataset.submitting === 'true') {
        event.preventDefault();
        return;
      }
      form.dataset.submitting = 'true';
      button.disabled = true;
      button.textContent = 'Creating drive…';
    });
    update();
  });

  if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;

  const read = (key) => {
    try { return sessionStorage.getItem(key); } catch { return null; }
  };
  const save = (key, value) => {
    try { sessionStorage.setItem(key, value); } catch { /* Storage can be disabled. */ }
  };

  document.querySelectorAll('[data-progress-key]').forEach((section) => {
    const key = `blanket-progress:${section.dataset.progressKey}`;
    const current = section.dataset.progress;
    const previous = read(key);
    if (previous !== null && previous !== current) {
      section.classList.add('status-updated');
      const oldCounts = previous.split(',').slice(0, 3).map(Number);
      const newCounts = current.split(',').slice(0, 3).map(Number);
      if (oldCounts.every(Number.isFinite) && newCounts.every(Number.isFinite)) {
        const patches = section.querySelectorAll('.patchwork .patch');
        const apply = (counts) => patches.forEach((patch, index) => {
          patch.className = `patch ${index < counts[0] ? 'delivered' : index < counts[0] + counts[1] ? 'on-way' : 'needed'}`;
        });
        apply(oldCounts);
        requestAnimationFrame(() => requestAnimationFrame(() => {
          apply(newCounts);
        }));
      }
    }
    save(key, current);
  });

  document.querySelectorAll('[data-plan-key]').forEach((plan) => {
    const key = `blanket-plan:${plan.dataset.planKey}`;
    const current = plan.dataset.planState;
    const previous = read(key);
    if (previous !== null && previous !== current) plan.classList.add('plan-updated');
    save(key, current);
  });
})();
