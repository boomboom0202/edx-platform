/**
 * The learners' progress pages of /grading/progress/ (ektu_grading): search, filter by status and
 * sorting of the table, and the window with a learner's grade for every assignment. The window is
 * filled from the JSON the page carries, as text and never as markup: names are typed by people.
 */
(function () {
  'use strict';

  var table = document.querySelector('[data-table]');
  if (!table) { return; }

  var source = document.getElementById('ektu-progress-window');
  var data = source ? JSON.parse(source.textContent) : null;
  var language = document.documentElement.lang || undefined;
  var body = table.tBodies[0];
  var rows = Array.prototype.slice.call(body.rows);
  var search = document.querySelector('[data-search]');
  var found = document.querySelector('[data-found]');
  var nothing = document.querySelector('[data-nothing]');
  var statuses = Array.prototype.slice.call(document.querySelectorAll('button[data-status]'));
  var status = '';

  function fill(template, values) {
    return template.replace(/\{(\w+)\}/g, function (whole, name) { return name in values ? values[name] : whole; });
  }

  // --- the table -----------------------------------------------------------------------------

  function filter() {
    var text = search ? search.value.trim().toLowerCase() : '';
    var shown = 0;
    rows.forEach(function (row) {
      var fits = row.getAttribute('data-text').indexOf(text) !== -1 && (!status || row.getAttribute('data-status') === status);
      row.hidden = !fits;
      shown += fits ? 1 : 0;
    });
    table.hidden = !shown;
    nothing.hidden = !!shown;
    if (found && data) { found.textContent = fill(data.text.found, { count: shown }); }
  }

  function sort(heading) {
    var column = heading.cellIndex;
    var numbers = column > 0;
    // Numbers are looked at from the largest, names from the first letter.
    var ascending = heading.hasAttribute('aria-sort') ? heading.getAttribute('aria-sort') !== 'ascending' : !numbers;
    function value(row) { return row.cells[column].getAttribute('data-value'); }
    rows.sort(function (one, other) {
      var order = numbers ? value(one) - value(other) : value(one).localeCompare(value(other), language);
      return ascending ? order : -order;
    });
    rows.forEach(function (row) { body.appendChild(row); });
    table.querySelectorAll('th[aria-sort]').forEach(function (other) { other.removeAttribute('aria-sort'); });
    heading.setAttribute('aria-sort', ascending ? 'ascending' : 'descending');
  }

  if (search) { search.addEventListener('input', filter); }
  statuses.forEach(function (button) {
    button.addEventListener('click', function () {
      status = button.getAttribute('data-status');
      statuses.forEach(function (other) {
        other.classList.toggle('is-active', other === button);
        other.setAttribute('aria-pressed', other === button ? 'true' : 'false');
      });
      filter();
    });
  });
  table.querySelectorAll('[data-sort]').forEach(function (button) {
    button.addEventListener('click', function () { sort(button.closest('th')); });
  });
  var courses = document.querySelector('[data-switch]');
  if (courses) {
    courses.addEventListener('change', function () { window.location.assign(courses.value); });
  }
  filter();

  // --- the window ----------------------------------------------------------------------------

  var dialog = document.getElementById('ektu-learner');
  if (!data || !dialog || !dialog.showModal) { return; }
  var text = data.text;
  var opener = null;

  function make(tag, content, className) {
    var node = document.createElement(tag);
    if (content) { node.textContent = content; }
    if (className) { node.className = className; }
    return node;
  }

  function assignmentLine(assignment, mark, learner) {
    var line = make('li');
    var name = make('div', assignment.name);
    name.appendChild(make('small', assignment.chapter));
    line.appendChild(name);
    var result = make('div', '', 'ektu-learner__mark');
    var points = { earned: mark[0].toLocaleString(language), possible: mark[1].toLocaleString(language) };
    if (mark[2] === 'not_done') {
      result.appendChild(make('span', text.not_done));
    } else {
      if (mark[2] === 'done' || mark[0] > 0) {
        result.appendChild(make('strong', (mark[1] ? Math.round(mark[0] / mark[1] * 100) : 0) + '%'));
        result.appendChild(make('span', fill(text.points, points)));
      }
      if (mark[2] === 'waiting') {
        var link = make('a', text.waiting, 'ektu-log__pill ektu-log__pill--not_graded');
        link.href = learner.waiting_url;
        link.title = text.grade;
        result.appendChild(link);
      }
    }
    line.appendChild(result);
    return line;
  }

  function open(index) {
    var learner = data.learners[index];
    var plan = data.plans[learner.plan];
    dialog.querySelectorAll('[data-field]').forEach(function (node) {
      node.textContent = learner[node.getAttribute('data-field')];
    });
    dialog.querySelector('[data-percent]').textContent = learner.percent + '%';
    dialog.querySelector('[data-fill]').style.width = Math.min(learner.percent, 100) + '%';
    dialog.querySelector('[data-last-visit]').textContent = [learner.seen, learner.seen_ago].filter(Boolean).join(', ');
    dialog.querySelector('[data-certificate]').hidden = !learner.certificate;
    dialog.querySelector('[data-course-page]').href = learner.course_url;

    var kinds = dialog.querySelector('[data-kinds]');
    kinds.textContent = '';
    plan.kinds.forEach(function (kind, position) {
      var result = learner.kinds[position];
      if (!result.count) { return; }
      var section = make('section', '', 'ektu-learner__kind');
      var head = make('div', '', 'ektu-learner__kind-head');
      head.appendChild(make('h3', kind.name));
      head.appendChild(make('span', fill(text.weight, { percent: kind.weight }) + ' · ' + fill(text.done, result)));
      head.appendChild(make('strong', result.percent + '%'));
      section.appendChild(head);
      var list = make('ul', '', 'ektu-learner__list');
      plan.assignments.forEach(function (assignment, number) {
        if (assignment.kind === position) { list.appendChild(assignmentLine(assignment, learner.marks[number], learner)); }
      });
      section.appendChild(list);
      kinds.appendChild(section);
    });

    document.documentElement.style.overflow = 'hidden';
    dialog.showModal();
    dialog.querySelector('.ektu-learner__body').scrollTop = 0;
  }

  table.querySelectorAll('[data-open]').forEach(function (button) {
    button.addEventListener('click', function () {
      opener = button;
      open(Number(button.getAttribute('data-open')));
    });
  });
  dialog.querySelector('[data-close]').addEventListener('click', function () { dialog.close(); });
  // A click on the dimmed page around the window closes it: there is nothing here to lose.
  dialog.addEventListener('click', function (event) { if (event.target === dialog) { dialog.close(); } });
  dialog.addEventListener('close', function () {
    document.documentElement.style.overflow = '';
    if (opener) { opener.focus(); }
  });
}());
