/* Fleet web behaviour: the live action page and the live fleet view. Every page still works without this file. */
(function () {
  'use strict';

  var WORDS = { pending: 'Waiting', running: 'Running', ok: 'Done', failed: 'Failed', skipped: 'Already done' };

  function one(selector, root) { return (root || document).querySelector(selector); }
  function all(selector, root) { return Array.prototype.slice.call((root || document).querySelectorAll(selector)); }
  function make(tag, className, text) {
    var node = document.createElement(tag);
    if (className) { node.className = className; }
    if (text !== undefined) { node.textContent = text; }
    return node;
  }
  function seconds(value) {
    value = Math.max(0, Math.round(value));
    return value < 60 ? value + 's' : Math.floor(value / 60) + 'm ' + (value % 60) + 's';
  }

  /* ---- action page: tasks tick off as the stream reports them, the log follows the end ---- */
  function initJob(root) {
    var jobId = root.getAttribute('data-job');
    var log = one('[data-log]', root) || one('#job-log', root);
    var filter = one('[data-log-filter]', root);
    var follow = one('[data-log-follow]', root);
    var meter = one('progress', root);
    var count = one('.job-count', root);
    var badge = one('.job-badge', root);
    var clock = one('.job-time', root);
    var title = root.getAttribute('data-title') || document.title;
    var lines = log.textContent === 'Waiting for the first step...' ? [] : log.textContent.split('\n');
    var total = all('[data-step]', root).length;

    function paintLog() {
      var needle = filter && filter.value.trim().toLowerCase();
      var shown = needle ? lines.filter(function (l) { return l.toLowerCase().indexOf(needle) !== -1; }) : lines;
      log.textContent = shown.length ? shown.join('\n') : (lines.length ? 'No log line matches the filter.' : 'Waiting for the first step...');
      if (follow && follow.checked) { log.scrollTop = log.scrollHeight; }
    }
    function counts() {
      var done = all('[data-step]', root).filter(function (li) { var s = li.getAttribute('data-state'); return s === 'ok' || s === 'skipped' || s === 'failed'; }).length;
      total = all('[data-step]', root).length;
      if (meter && total) { meter.max = total; meter.value = done; }
      if (count && total) { count.textContent = done + ' of ' + total + ' steps'; }
      return done;
    }
    function addSteps(steps) {
      var wrap = one('.tasks-wrap', root);
      if (!wrap) { wrap = make('div', 'tasks-wrap'); wrap.setAttribute('data-testid', 'job-tasks'); root.insertBefore(wrap, one('.log-tools', root)); }
      steps.forEach(function (st) {
        var name = st.node ? st.label.split(': ').slice(1).join(': ') : st.label;
        var node = st.node || 'Steps';
        var group = all('.task-group', wrap).filter(function (g) { return g.getAttribute('data-node') === node; })[0];
        if (!group) {
          group = make('section', 'task-group');
          group.setAttribute('data-node', node);
          group.appendChild(make('h3', '', node));
          group.appendChild(make('ol', 'tasks'));
          wrap.appendChild(group);
        }
        var li = make('li');
        li.setAttribute('data-step', st.id);
        li.setAttribute('data-state', 'pending');
        var mark = make('span', 'mark'); mark.setAttribute('aria-hidden', 'true');
        li.appendChild(mark);
        li.appendChild(make('span', 'task-name', name));
        li.appendChild(make('span', 'sr', WORDS.pending));
        li.appendChild(make('span', 'took', ''));
        one('.tasks', group).appendChild(li);
      });
      if (meter && !meter.hasAttribute('max')) { meter.setAttribute('value', '0'); }
    }
    function setStep(event) {
      var li = all('[data-step]', root).filter(function (n) { return n.getAttribute('data-step') === event.id; })[0];
      if (!li) { return; }
      li.setAttribute('data-state', event.state);
      one('.sr', li).textContent = WORDS[event.state];
      one('.took', li).textContent = event.seconds ? event.seconds + 's' : '';
      if (event.state === 'running') { li.scrollIntoView({ block: 'nearest' }); }
    }

    var started = Number(clock.getAttribute('data-since')) * 1000;
    var timer = setInterval(function () {
      if (root.getAttribute('data-state') === 'running') { clock.textContent = seconds((Date.now() - started) / 1000); }
    }, 1000);

    function finished(event) {
      clearInterval(timer);
      root.setAttribute('data-state', event.state);
      document.title = (event.state === 'ok' ? 'Finished: ' : 'Failed: ') + title;
      // The server page carries the final result, the closing log, and the history link.
      setTimeout(function () { window.location.reload(); }, 500);
    }

    var source = new EventSource('/jobs/' + encodeURIComponent(jobId) + '/events?after=' + root.getAttribute('data-after'));
    source.onmessage = function (message) {
      var event = JSON.parse(message.data);
      if (event.type === 'plan') { addSteps(event.steps); counts(); }
      else if (event.type === 'step') { setStep(event); var done = counts(); document.title = done + '/' + total + ' ' + title; }
      else if (event.type === 'line') { lines.push(event.text); paintLog(); }
      else if (event.type === 'done') { source.close(); finished(event); }
    };
    source.onerror = function () {
      // The stream ended or dropped: the server page shows where the action stands.
      source.close();
      setTimeout(function () { window.location.reload(); }, 2000);
    };
    if (filter) { filter.addEventListener('input', paintLog); }
    paintLog();
  }

  /* ---- filter on a finished action page ---- */
  function initStaticLog(root) {
    var log = one('#job-log', root);
    var filter = one('[data-log-filter]', root);
    var lines = log.textContent.split('\n');
    if (filter) {
      filter.addEventListener('input', function () {
        var needle = filter.value.trim().toLowerCase();
        var shown = needle ? lines.filter(function (l) { return l.toLowerCase().indexOf(needle) !== -1; }) : lines;
        log.textContent = shown.length ? shown.join('\n') : 'No log line matches the filter.';
      });
    }
    var follow = one('[data-log-follow]', root);
    if (follow) { follow.checked = false; }
  }

  /* ---- live fleet view: numbers and states refresh while the tab is visible ---- */
  function relative(seconds) {
    return seconds < 90 ? Math.max(0, seconds) + ' seconds ago' : Math.round(seconds / 60) + ' minutes ago';
  }
  var STATE = {
    online: ['ok', 'Online', 'var(--success-dot)'], degraded: ['warn', 'Containers need attention', 'var(--warning-dot)'],
    offline: ['bad', 'Unreachable', 'var(--danger-dot)'], unknown: ['', 'Not probed', 'var(--subtle)']
  };
  function field(node, name) {
    return all('[data-live-node]').filter(function (e) { return e.getAttribute('data-live-node') === node && e.getAttribute('data-live-field') === name; });
  }
  function paintGauge(el, value) {
    if (value === null || value === undefined) { return; }
    var meter = one('meter', el), num = one('.gauge-n', el);
    if (meter) { meter.value = value; }
    if (num) { num.textContent = value + '%'; }
  }
  function initLive() {
    var status = one('[data-live-status]');
    var banner = one('[data-testid=running-banner]');
    var lastUpdate = status && Number(status.getAttribute('data-updated')) || 0;
    var interval = status ? Number(status.getAttribute('data-interval')) : 0;
    function paint(data) {
      Object.keys(data.nodes).forEach(function (name) {
        var n = data.nodes[name];
        var st = STATE[n.state] || STATE.unknown;
        field(name, 'state').forEach(function (el) {
          var word = one('.state', el);
          if (word) { word.className = 'state ' + st[0]; word.textContent = st[1]; }
        });
        field(name, 'dot').forEach(function (el) { el.setAttribute('fill', st[2]); });
        field(name, 'memory').forEach(function (el) { paintGauge(el, n.memory); });
        field(name, 'disk').forEach(function (el) { paintGauge(el, n.disk); });
      });
      if (data.updated) { lastUpdate = data.updated; }
    }
    function tick() {
      if (document.hidden) { return; }
      fetch('/api/live', { cache: 'no-store' }).then(function (r) { return r.json(); }).then(function (data) {
        paint(data);
        paintMap(data.map);
        if (data.job && !banner && !one('.job[data-job]') && !one('[data-testid=deploy-running]')) { window.location.reload(); }
        if (!data.job && banner) { window.location.reload(); }
      }).catch(function () { /* the next tick tries again */ });
    }
    setInterval(function () {
      if (status && lastUpdate) {
        var text = 'Probed ' + relative(Math.round(Date.now() / 1000 - lastUpdate)) + (interval ? ', every ' + interval + ' seconds.' : '.');
        status.textContent = text;
      }
    }, 1000);
    setInterval(tick, 10000);
    document.addEventListener('visibilitychange', tick);
  }

  /* ---- container logs: poll the tail while the box is ticked ---- */
  function initLogs(root) {
    var log = one('#job-log', root);
    var poll = one('[data-log-poll]', root);
    var filter = one('[data-log-filter]', root);
    var text = log.textContent;
    function paint() {
      var needle = filter && filter.value.trim().toLowerCase();
      var lines = text.split('\n');
      var shown = needle ? lines.filter(function (l) { return l.toLowerCase().indexOf(needle) !== -1; }) : lines;
      log.textContent = shown.join('\n') || 'No log line matches the filter.';
      log.scrollTop = log.scrollHeight;
    }
    if (filter) { filter.addEventListener('input', paint); }
    setInterval(function () {
      if (!poll.checked || document.hidden) { return; }
      fetch(root.getAttribute('data-logs-url'), { cache: 'no-store' }).then(function (r) { return r.text(); }).then(function (t) { text = t; paint(); });
    }, 5000);
    paint();
  }

  /* ---- tables: one that does not fit its box wraps its cells, then becomes one card per row; none scrolls sideways ---- */
  function fitTable(wrap) {
    var table = one('table', wrap);
    if (!table || !wrap.clientWidth) { return; }
    table.classList.remove('is-tight', 'is-stacked');
    if (table.offsetWidth > wrap.clientWidth) { table.classList.add('is-tight'); }
    if (table.offsetWidth > wrap.clientWidth) { table.classList.remove('is-tight'); table.classList.add('is-stacked'); }
    wrap.removeAttribute('tabindex');
  }
  function initTables() {
    var widths = new WeakMap();
    // A closed section has no width, so its tables are measured when it opens. Stacking changes only the height.
    var sizes = new ResizeObserver(function (entries) {
      entries.forEach(function (entry) {
        if (widths.get(entry.target) !== entry.contentRect.width) { widths.set(entry.target, entry.contentRect.width); fitTable(entry.target); }
      });
    });
    all('.tablewrap').forEach(function (wrap) { fitTable(wrap); sizes.observe(wrap); });
  }

  /* ---- field help: Escape hides the open help until the field loses focus or the pointer leaves ---- */
  document.addEventListener('keydown', function (event) {
    var label = event.key === 'Escape' && event.target.closest && event.target.closest('label');
    if (label && one('.tip', label)) { label.setAttribute('data-tip-closed', ''); }
  });
  function closedLabel(event) { return event.target.closest && event.target.closest('label[data-tip-closed]'); }
  document.addEventListener('focusout', function (event) {
    var label = closedLabel(event);
    if (label) { label.removeAttribute('data-tip-closed'); }
  });
  document.addEventListener('mouseout', function (event) {
    var label = closedLabel(event);
    if (label && !label.contains(event.relatedTarget) && !label.contains(document.activeElement)) { label.removeAttribute('data-tip-closed'); }
  });

  /* ---- theme: follows the system until the toggle chooses; the choice stays in this browser ---- */
  function initTheme() {
    var button = one('[data-theme-toggle]');
    var order = ['system', 'light', 'dark'];
    var names = { system: 'System', light: 'Light', dark: 'Dark' };
    function current() { try { return localStorage.getItem('fleet-theme') || 'system'; } catch (e) { return 'system'; } }
    function apply(choice) {
      if (choice === 'system') { document.documentElement.removeAttribute('data-theme'); } else { document.documentElement.setAttribute('data-theme', choice); }
      if (button) {
        button.setAttribute('data-choice', choice);
        button.setAttribute('aria-label', 'Theme: ' + names[choice]);
        button.title = 'Theme: ' + names[choice];
      }
    }
    apply(current());
    if (button) {
      button.addEventListener('click', function () {
        var next = order[(order.indexOf(current()) + 1) % order.length];
        try { localStorage.setItem('fleet-theme', next); } catch (e) { /* the choice applies to this page only */ }
        apply(next);
      });
    }
  }

  /* ---- phone menu: the links open from a button, so they do not push every page down ---- */
  function initMenu() {
    var button = one('[data-menu-toggle]');
    if (!button) { return; }
    button.hidden = false;
    function open(on) { button.setAttribute('aria-expanded', String(on)); }
    button.addEventListener('click', function () { open(button.getAttribute('aria-expanded') !== 'true'); });
    one('.side').addEventListener('keydown', function (event) {
      if (event.key === 'Escape' && button.getAttribute('aria-expanded') === 'true') { open(false); button.focus(); }
    });
  }

  /* ---- fleet map: zoom, pan, full screen, details, and line states from the live poll ---- */
  function initMap(root) {
    var view = one('.map-view', root);
    var svg = one('svg', view);
    var base = svg.getAttribute('viewBox').split(' ').map(Number);
    var box = base.slice();
    var side = one('.map-side', root);
    var moving = false;
    var last = null;
    var start = null;
    var dragged = false;
    var chosen = '';

    function put() { svg.setAttribute('viewBox', box.map(function (n) { return Math.round(n * 10) / 10; }).join(' ')); }
    function zoom(factor, cx, cy) {
      var w = Math.min(base[2] * 4, Math.max(base[2] / 6, box[2] / factor));
      var k = w / box[2];
      cx = cx === undefined ? box[0] + box[2] / 2 : cx;
      cy = cy === undefined ? box[1] + box[3] / 2 : cy;
      box = [cx - (cx - box[0]) * k, cy - (cy - box[1]) * k, w, box[3] * k];
      put();
    }
    function pan(dx, dy) { box[0] += dx * box[2]; box[1] += dy * box[3]; put(); }
    function reset() { box = base.slice(); put(); }
    function full(on) {
      root.classList.toggle('is-full', on);
      var button = one('[data-map-act=full]', root);
      if (button) { button.setAttribute('aria-pressed', String(on)); button.textContent = on ? 'Exit full screen' : 'Full screen'; }
    }
    function select(name) {
      // The chosen host again, or no host, closes the details. Focus returns to the host only when it was inside them.
      var before = chosen;
      var inside = side.contains(document.activeElement);
      if (name === chosen) { name = ''; }
      chosen = name;
      all('.node', svg).forEach(function (n) { n.classList.toggle('selected', n.getAttribute('data-node') === name); });
      all('.map-detail', side).forEach(function (d) { d.hidden = d.getAttribute('data-detail') !== name; });
      side.hidden = !name;
      svg.classList.toggle('chosen', !!name);
      paintLinks();
      var open = all('.map-detail', side).filter(function (d) { return !d.hidden; })[0];
      if (open) { one('h3', open).setAttribute('tabindex', '-1'); one('h3', open).focus(); }
      else if (before && inside) { all('.node', svg).filter(function (n) { return n.getAttribute('data-node') === before; }).forEach(function (n) { n.focus({ preventScroll: true }); }); }
    }
    // A cleared kind of line still shows for the chosen host.
    function paintLinks() {
      var kinds = all('[data-map-kind]', root).filter(function (k) { return k.checked; }).map(function (k) { return k.getAttribute('data-map-kind'); });
      all('path.link', svg).forEach(function (l) {
        var own = !!chosen && (l.getAttribute('data-from') === chosen || l.getAttribute('data-to') === chosen);
        l.classList.toggle('own', own);
        l.toggleAttribute('hidden', !own && kinds.indexOf(l.getAttribute('data-kind')) < 0);
      });
    }
    function point(event) {
      var r = svg.getBoundingClientRect();
      return [box[0] + (event.clientX - r.left) / r.width * box[2], box[1] + (event.clientY - r.top) / r.height * box[3]];
    }

    // A host reached with the keyboard scrolls into the visible part of the map.
    svg.addEventListener('focusin', function (event) {
      var node = event.target.closest && event.target.closest('.node');
      var rect = node && one('rect', node);
      if (!rect) { return; }
      var x = Number(rect.getAttribute('x')), y = Number(rect.getAttribute('y')), w = Number(rect.getAttribute('width')), h = Number(rect.getAttribute('height'));
      if (x < box[0] || y < box[1] || x + w > box[0] + box[2] || y + h > box[1] + box[3]) {
        box[0] = x + w / 2 - box[2] / 2; box[1] = y + h / 2 - box[3] / 2; put();
      }
    });
    one('.map-tools', root).addEventListener('click', function (event) {
      var act = event.target.getAttribute && event.target.getAttribute('data-map-act');
      if (act === 'in') { zoom(1.4); } else if (act === 'out') { zoom(1 / 1.4); } else if (act === 'reset') { reset(); } else if (act === 'full') { full(!root.classList.contains('is-full')); }
    });
    svg.addEventListener('click', function (event) {
      var node = event.target.closest && event.target.closest('.node[data-node]');
      if (node) { event.preventDefault(); if (!dragged) { select(node.getAttribute('data-node')); } }
    });
    view.addEventListener('wheel', function (event) {
      if (!event.ctrlKey && !event.metaKey) { return; }
      event.preventDefault();
      var p = point(event);
      zoom(event.deltaY < 0 ? 1.2 : 1 / 1.2, p[0], p[1]);
    }, { passive: false });
    // A drag may start on a host. The pointer is captured only once it moves, so a plain press still reaches the host.
    view.addEventListener('pointerdown', function (event) { moving = true; dragged = false; start = last = [event.clientX, event.clientY]; });
    view.addEventListener('dragstart', function (event) { event.preventDefault(); });
    view.addEventListener('pointermove', function (event) {
      if (!moving) { return; }
      if (event.buttons === 0) { stop(); return; }
      if (!dragged) {
        if (Math.hypot(event.clientX - start[0], event.clientY - start[1]) <= 4) { return; }
        dragged = true; view.classList.add('dragging'); view.setPointerCapture(event.pointerId);
      }
      var r = svg.getBoundingClientRect();
      box[0] -= (event.clientX - last[0]) / r.width * box[2]; box[1] -= (event.clientY - last[1]) / r.height * box[3];
      last = [event.clientX, event.clientY];
      put();
    });
    function stop() { moving = false; view.classList.remove('dragging'); setTimeout(function () { dragged = false; }, 0); }
    // A press on the empty map that is not a drag closes the details.
    view.addEventListener('pointerup', function (event) { if (moving && !dragged && !event.target.closest('.node')) { select(''); } stop(); });
    side.addEventListener('click', function (event) { if (event.target.closest('[data-map-close]')) { select(''); } });
    view.addEventListener('pointercancel', stop);
    root.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') {
        if (root.classList.contains('is-full')) { full(false); } else { select(''); }
        return;
      }
      if (event.target.closest && event.target.closest('input, select, textarea')) { return; }
      var onView = event.target === view;
      if (event.key === '+' || event.key === '=') { zoom(1.4); }
      else if (event.key === '-') { zoom(1 / 1.4); }
      else if (event.key === '0') { reset(); }
      else if (event.key.toLowerCase() === 'f' && onView) { full(!root.classList.contains('is-full')); }
      else if (onView && event.key === 'ArrowLeft') { pan(-0.1, 0); }
      else if (onView && event.key === 'ArrowRight') { pan(0.1, 0); }
      else if (onView && event.key === 'ArrowUp') { pan(0, -0.1); }
      else if (onView && event.key === 'ArrowDown') { pan(0, 0.1); }
      else if (event.target.closest && event.target.closest('.node[data-node]') && (event.key === 'Enter' || event.key === ' ')) { event.preventDefault(); select(event.target.closest('.node').getAttribute('data-node')); }
      else { return; }
      if (event.target === view) { event.preventDefault(); }
    });
    all('[data-map-kind]', root).forEach(function (box2) {
      box2.addEventListener('change', paintLinks);
    });
    // A narrow screen starts readable at the first columns, and tall enough to show the hosts of a short, wide map.
    if (view.clientWidth && view.clientWidth < 700) {
      box[2] = base[2] / 2.2;
      box[3] = Math.min(base[3], box[2] * 0.9);
      svg.style.aspectRatio = box[2] + ' / ' + box[3];
      put();
    }
  }

  var LINK_WORD = { live: 'Current', updating: 'Fleet is working on it', stale: 'Stale', failed: 'Failed', unknown: 'Not probed' };
  function paintMap(map) {
    if (!map) { return; }
    Object.keys(map.nodes).forEach(function (name) {
      all('.fleet-map .node[data-node]').forEach(function (el) {
        if (el.getAttribute('data-node') !== name) { return; }
        el.setAttribute('data-health', map.nodes[name].health);
        if (map.nodes[name].busy) { el.setAttribute('data-busy', ''); } else { el.removeAttribute('data-busy'); }
      });
    });
    Object.keys(map.links).forEach(function (id) {
      all('.fleet-map [data-link]').forEach(function (el) {
        if (el.getAttribute('data-link') !== id) { return; }
        if (el.tagName === 'path') { el.setAttribute('data-activity', map.links[id]); }
        else { var w = one('.link-word', el); if (w) { w.textContent = LINK_WORD[map.links[id]]; } }
      });
    });
  }

  var logs = one('.job[data-logs-url]');
  if (logs) { initLogs(logs); }
  if (one('[data-live-node]') || one('.fleet-map')) { initLive(); }
  initTheme();
  initMenu();
  initTables();
  all('.fleet-map').forEach(initMap);

  var job = one('.job[data-job]');
  if (job) {
    if (job.getAttribute('data-state') === 'running') { initJob(job); } else { initStaticLog(job); }
  }
})();
