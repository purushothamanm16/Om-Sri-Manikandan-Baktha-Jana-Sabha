/* Manikandan Bhaktha Jana Sabha – frontend (vanilla JS). No secrets live here.
   One generic page (sheet.html) is built from the sheet's config embedded by the server. */
(() => {
  'use strict';

  const $ = (sel, root = document) => root.querySelector(sel);
  const nf = new Intl.NumberFormat('en-IN', { minimumFractionDigits: 0, maximumFractionDigits: 2 });
  const money = (v) => '₹' + nf.format(v);
  const MONEY_KEYS = new Set(['amount', 'payment']);

  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  };

  function uuid() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
    const b = crypto.getRandomValues(new Uint8Array(16));
    b[6] = (b[6] & 0x0f) | 0x40; b[8] = (b[8] & 0x3f) | 0x80;
    const h = [...b].map((x) => x.toString(16).padStart(2, '0')).join('');
    return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
  }

  // ---------------------------------------------------------------- toasts
  function toast(message, kind = 'success') {
    const t = el('div', `toast ${kind}`, message);
    $('#toasts').appendChild(t);
    setTimeout(() => { t.classList.add('out'); setTimeout(() => t.remove(), 400); }, kind === 'error' ? 7000 : 4500);
  }

  // ---------------------------------------------------------------- API helper
  class ApiError extends Error {
    constructor(message, status, duplicate) { super(message); this.status = status; this.duplicate = !!duplicate; }
  }

  async function api(method, url, body) {
    let res;
    try {
      res = await fetch(url, {
        method,
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'fetch' },
        body: body ? JSON.stringify(body) : undefined,
      });
    } catch (e) {
      throw new ApiError('Network error. Please check your connection and try again.', 0);
    }
    if (res.status === 401) {
      window.location.href = '/login?expired=1';
      throw new ApiError('Your session has expired.', 401);
    }
    let data = {};
    try { data = await res.json(); } catch (e) { /* non-JSON error page */ }
    if (!res.ok) throw new ApiError(data.error || 'Something went wrong. Please try again.', res.status, data.duplicate);
    return data;
  }

  function setBusy(btn, busy, text) {
    btn.disabled = busy;
    btn.classList.toggle('loading', busy);
    if (text) btn.textContent = busy ? 'Please wait…' : text;
  }

  function showFormError(box, msg) {
    box.textContent = msg || '';
    box.hidden = !msg;
  }

  const toInputDate = (s) => {
    const m = /^(\d{2})-(\d{2})-(\d{4})/.exec(s || '');
    return m ? `${m[3]}-${m[2]}-${m[1]}` : '';
  };

  // ================================================================ SHEET PAGE
  function initSheet() {
    const cfg = JSON.parse($('#sheet-config').textContent);
    const slug = cfg.slug;
    const lookups = { books: null, bookList: [], booksFailed: false, busNames: null };
    const hasBus = cfg.fields.some((f) => f.source === 'bus_names');

    // ------------------------------------------------ generic form builder
    function setOptions(select, list) {
      const current = select.value;
      select.replaceChildren(new Option('Select…', ''));
      list.forEach((o) => select.append(new Option(o, o)));
      if (current && list.includes(current)) select.value = current;
    }

    function buildForm(container, prefix) {
      const inputs = {};
      const nameBoxes = {};
      container.replaceChildren();

      function showBookName(key) {
        const box = nameBoxes[key];
        const v = inputs[key].value.trim();
        box.className = 'lookup-name';
        if (!v) { box.textContent = 'Name will appear here'; box.classList.add('idle'); return; }
        if (!lookups.books) {
          box.textContent = lookups.booksFailed ? 'Book Details could not be loaded' : 'Loading Book Details…';
          box.classList.add('idle');
          return;
        }
        const name = /^\d+$/.test(v) ? lookups.books.get(Number(v)) : undefined;
        if (name) { box.textContent = name; box.classList.add('found'); }
        else { box.textContent = 'ERROR!'; box.classList.add('missing'); }
      }

      cfg.fields.forEach((f) => {
        const wrap = el('div', 'field');
        const id = `${prefix}-${f.key}`;
        const label = el('label', null, f.label);
        label.htmlFor = id;
        if (f.required === false) label.append(el('span', 'optional', ' (optional)'));

        let input;
        if (f.type === 'textarea') {
          input = el('textarea'); input.rows = 3; input.maxLength = 500;
        } else if (f.type === 'select') {
          input = el('select');
          setOptions(input, f.options || lookups.busNames || []);
        } else if (f.type === 'date') {
          input = el('input'); input.type = 'date';
        } else {
          input = el('input'); input.type = 'text'; input.autocomplete = 'off'; input.maxLength = 150;
          if (f.type === 'int' || f.type === 'book_no') { input.inputMode = 'numeric'; input.maxLength = 12; }
        }
        input.id = id; input.name = f.key;
        wrap.append(label, input);

        if (f.type === 'book_no') {
          const box = el('div', 'lookup-name');
          box.setAttribute('aria-live', 'polite');
          wrap.append(box);
          nameBoxes[f.key] = box;
          input.addEventListener('input', () => showBookName(f.key));
        }
        const err = el('p', 'field-error');
        err.dataset.for = f.key;
        wrap.append(err);
        const clearError = () => { err.textContent = ''; input.removeAttribute('aria-invalid'); };
        input.addEventListener('input', clearError);
        input.addEventListener('change', clearError);
        container.append(wrap);
        inputs[f.key] = input;
      });
      Object.keys(nameBoxes).forEach(showBookName);

      return {
        read() {
          const o = {};
          cfg.fields.forEach((f) => { o[f.key] = inputs[f.key].value; });
          return o;
        },
        write(vals) {
          cfg.fields.forEach((f) => {
            let v = vals[f.key] ?? '';
            if (f.type === 'date') v = toInputDate(String(v));
            const input = inputs[f.key];
            if (f.type === 'select' && v && ![...input.options].some((o) => o.value === String(v))) {
              input.append(new Option(String(v), String(v)));   // value no longer in the list: keep it visible
            }
            input.value = String(v);
          });
          Object.keys(nameBoxes).forEach(showBookName);
        },
        reset() {
          cfg.fields.forEach((f) => { inputs[f.key].value = ''; });
          Object.keys(nameBoxes).forEach(showBookName);
          this.showErrors({});
        },
        refresh() {
          cfg.fields.forEach((f) => { if (f.source === 'bus_names') setOptions(inputs[f.key], lookups.busNames || []); });
          Object.keys(nameBoxes).forEach(showBookName);
        },
        showErrors(errors) {
          container.querySelectorAll('.field-error').forEach((p) => { p.textContent = errors[p.dataset.for] || ''; });
          cfg.fields.forEach((f) => {
            if (errors[f.key]) inputs[f.key].setAttribute('aria-invalid', 'true');
            else inputs[f.key].removeAttribute('aria-invalid');
          });
          const first = Object.keys(errors)[0];
          if (first && inputs[first]) inputs[first].focus();
        },
      };
    }

    function validate(v) {
      const errors = {};
      cfg.fields.forEach((f) => {
        const val = (v[f.key] ?? '').trim();
        if (!val) { if (f.required !== false) errors[f.key] = `${f.label} is required.`; return; }
        if (f.type === 'int' || f.type === 'book_no') {
          if (!/^\d+$/.test(val)) errors[f.key] = `${f.label} must be a whole number (digits only).`;
          else if (Number(val) <= 0) errors[f.key] = `${f.label} must be greater than zero.`;
        }
        if (f.type === 'book_no' && !errors[f.key]) {
          if (!lookups.books) errors[f.key] = 'Book Details are not loaded yet. Please wait or reload the page.';
          else if (!lookups.books.has(Number(val))) errors[f.key] = 'ERROR! This Book No is not in Book Details.';
        }
        if (f.type === 'select') {
          const list = f.options || lookups.busNames;
          if (!list) errors[f.key] = `The ${f.label} list is not loaded yet. Please reload the page.`;
          else if (!list.includes(val)) errors[f.key] = `Choose a valid ${f.label} from the list.`;
        }
      });
      return errors;
    }

    // ------------------------------------------------ lookups
    function renderBooks() {
      const body = $('#books-body');
      if (!body) return;
      const q = ($('#books-filter').value || '').trim().toLowerCase();
      body.replaceChildren();
      lookups.bookList
        .filter((b) => !q || String(b.no).includes(q) || b.name.toLowerCase().includes(q))
        .forEach((b) => {
          const tr = el('tr');
          tr.append(el('td', 'no', b.no), el('td', 'name', b.name));
          body.append(tr);
        });
      $('#books-count').textContent = lookups.books ? `(${lookups.bookList.length})` : '';
    }

    async function loadBooks() {
      try {
        const d = await api('GET', '/api/lookups/books');
        lookups.bookList = d.books;
        lookups.books = new Map(d.books.map((b) => [b.no, b.name]));
        lookups.booksFailed = false;
      } catch (err) {
        if (err.status === 401) return;
        lookups.booksFailed = true;
        toast(err.message, 'error');
      }
      entryForm.refresh(); editForm.refresh(); renderBooks();
    }

    async function loadBusNames() {
      try {
        lookups.busNames = (await api('GET', '/api/lookups/bus-names')).names;
      } catch (err) {
        if (err.status !== 401) toast(err.message, 'error');
        return;
      }
      entryForm.refresh(); editForm.refresh();
    }

    // ------------------------------------------------ recent records
    const status = $('#list-status');
    const tableWrap = $('#table-wrap');
    const head = $('#tx-head');
    const body = $('#tx-body');
    const cards = $('#tx-cards');
    const accent = cfg.tone === 'debit' ? 'debit' : 'credit';
    let records = [];

    const fmt = (key, v) => {
      if (v === '' || v == null) return '—';
      return MONEY_KEYS.has(key) && typeof v === 'number' ? money(v) : String(v);
    };

    function editButton(rec) {
      const b = el('button', 'btn-edit', 'Edit');
      b.type = 'button';
      b.setAttribute('aria-label', `Edit record in ${cfg.title}`);
      b.addEventListener('click', () => openEdit(rec));
      return b;
    }

    function render() {
      head.replaceChildren(); body.replaceChildren(); cards.replaceChildren();
      cfg.columns.forEach((c) => head.append(el('th', null, c.label)));
      head.append(el('th', null, 'Action'));

      records.forEach((rec) => {
        const tr = el('tr', accent);
        cfg.columns.forEach((c) => {
          const cls = c.key === 'description' ? 'desc' : MONEY_KEYS.has(c.key) ? `amount ${accent}` : c.key === 'timestamp' ? 'stamp' : '';
          tr.append(el('td', cls, fmt(c.key, rec.values[c.key])));
        });
        const act = el('td'); act.append(editButton(rec)); tr.append(act);
        body.append(tr);

        const card = el('article', `tx-card ${accent}`);
        const dl = el('dl');
        cfg.columns.forEach((c) => {
          dl.append(el('dt', null, c.label), el('dd', MONEY_KEYS.has(c.key) ? `amount ${accent}` : '', fmt(c.key, rec.values[c.key])));
        });
        card.append(dl, editButton(rec));
        cards.append(card);
      });
    }

    async function loadRecent() {
      status.hidden = false; status.className = 'status'; status.textContent = 'Loading…';
      try {
        records = (await api('GET', `/api/sheets/${slug}/recent`)).records || [];
        if (!records.length) {
          status.textContent = 'No records in this sheet yet.';
          tableWrap.hidden = true; cards.replaceChildren();
          return;
        }
        status.hidden = true; tableWrap.hidden = false; render();
      } catch (err) {
        if (err.status === 401) return;
        tableWrap.hidden = true; cards.replaceChildren();
        status.className = 'status error';
        status.textContent = err.message + ' ';
        const retry = el('button', 'btn-edit', 'Try again');
        retry.type = 'button'; retry.addEventListener('click', loadRecent);
        status.append(retry);
      }
    }

    // ------------------------------------------------ new entry
    const entryForm = buildForm($('#entry-fields'), 'new');
    const form = $('#entry-form');
    const btn = $('#submit-btn');
    const formError = $('#form-error');
    let clientId = uuid();      // reused on retry, so a retry can never double-post
    let busy = false;

    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (busy) return;
      const data = entryForm.read();
      const errors = validate(data);
      entryForm.showErrors(errors);
      showFormError(formError, '');
      if (Object.keys(errors).length) return;

      busy = true; setBusy(btn, true, 'Submit');
      try {
        await api('POST', `/api/sheets/${slug}/records`, { ...data, client_id: clientId });
        toast(`Record added to ${cfg.title}.`);
        entryForm.reset(); clientId = uuid();
        loadRecent();
      } catch (err) {
        if (err.duplicate) {
          toast('This entry was already recorded.', 'info');
          entryForm.reset(); clientId = uuid(); loadRecent();
        } else if (err.status !== 401) {
          showFormError(formError, err.message);   // form values are kept
        }
      } finally {
        busy = false; setBusy(btn, false, 'Submit');
      }
    });

    // ------------------------------------------------ edit / delete
    const dialog = $('#edit-dialog');
    const editFormEl = $('#edit-form');
    const editForm = buildForm($('#edit-fields'), 'edit');
    const saveBtn = $('#edit-save');
    const deleteBtn = $('#edit-delete');
    const editError = $('#edit-error');
    let editing = null;

    function openEdit(rec) {
      editing = rec;
      editForm.write(rec.values);
      editForm.showErrors({});
      showFormError(editError, '');
      const bits = [];
      if (cfg.has_serial && rec.values.no !== undefined) bits.push(`No. ${rec.values.no}`);
      if (rec.values.timestamp) bits.push(`Submitted ${rec.values.timestamp}`);
      $('#edit-meta').textContent = bits.join(' · ');
      dialog.showModal();
    }

    $('#edit-cancel').addEventListener('click', () => { if (!busy) dialog.close(); });
    dialog.addEventListener('cancel', (e) => { if (busy) e.preventDefault(); });

    function afterFailure(err) {
      if ([403, 404, 409].includes(err.status)) loadRecent();   // list was out of date
      if (err.status !== 401) showFormError(editError, err.message);   // modal stays open
    }

    editFormEl.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (busy || !editing) return;
      const data = editForm.read();
      const errors = validate(data);
      editForm.showErrors(errors);
      showFormError(editError, '');
      if (Object.keys(errors).length) return;

      busy = true; setBusy(saveBtn, true, 'Save Changes'); deleteBtn.disabled = true;
      try {
        await api('PUT', `/api/sheets/${slug}/records/${editing.row}`, { ...data, token: editing.token });
        dialog.close();
        toast('Record updated.');
        await loadRecent();
      } catch (err) {
        afterFailure(err);
      } finally {
        busy = false; setBusy(saveBtn, false, 'Save Changes'); deleteBtn.disabled = false;
      }
    });

    deleteBtn.addEventListener('click', async () => {
      if (busy || !editing) return;
      if (!confirm(`Delete this record from ${cfg.title}?\n\nIt will be removed from the spreadsheet` +
                   `${cfg.has_serial ? ' and the numbers below it will be updated' : ''}. This cannot be undone.`)) return;
      busy = true; deleteBtn.disabled = true; saveBtn.disabled = true;
      showFormError(editError, '');
      try {
        await api('DELETE', `/api/sheets/${slug}/records/${editing.row}?token=${encodeURIComponent(editing.token)}`);
        dialog.close();
        toast(cfg.has_serial ? 'Record deleted and numbering updated.' : 'Record deleted.');
        await loadRecent();
      } catch (err) {
        afterFailure(err);
      } finally {
        busy = false; deleteBtn.disabled = false; saveBtn.disabled = false;
      }
    });

    // ------------------------------------------------ books panel + start-up
    if ($('#books-panel')) {
      $('#books-filter').addEventListener('input', renderBooks);
      $('#books-reload').addEventListener('click', loadBooks);
    }
    loadRecent();
    if (cfg.has_books) loadBooks();
    if (hasBus) loadBusNames();
  }

  if (document.body.dataset.page === 'sheet') initSheet();
})();
