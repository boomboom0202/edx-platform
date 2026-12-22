/**
 * The grading window of /grading/ (ektu_grading): shows the learner's file next to the grade field
 * and saves the grade without leaving the list. Everything it shows comes from the JSON the page
 * carries and is written as text, never as markup: names, file names and comments are typed by people.
 */
(function () {
  'use strict';

  var dialog = document.getElementById('ektu-grade');
  var source = document.getElementById('ektu-grading-window');
  if (!dialog || !source || !dialog.showModal) { return; }

  var data = JSON.parse(source.textContent);
  var works = data.works;
  var text = data.text;
  var form = dialog.querySelector('form');
  var preview = dialog.querySelector('[data-preview]');
  var error = dialog.querySelector('[data-error]');
  var save = dialog.querySelector('[data-save]');
  var announce = document.querySelector('[data-announce]');
  var current = null;

  function part(name) { return dialog.querySelector('[data-' + name + ']'); }

  // Signing in again in another tab changes the token, so the cookie is read at the time of saving.
  function csrfToken() {
    var cookie = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return cookie ? decodeURIComponent(cookie[1]) : form.elements.csrfmiddlewaretoken.value;
  }

  function saveLabel(work) { return work.final ? text.save : text.send; }

  function showError(message) {
    error.textContent = message || '';
    form.elements.grade.setAttribute('aria-invalid', message ? 'true' : 'false');
  }

  function showFile(work) {
    preview.textContent = '';
    var element = null;
    if (work.shown_as === 'pdf') {
      element = document.createElement('iframe');
      element.title = work.filename;
    } else if (work.shown_as === 'image') {
      element = document.createElement('img');
      element.alt = work.filename;
    }
    if (element) {
      // The page thumbnails of the PDF viewer would take a third of the window.
      element.src = work.file_url + '?view=1' + (work.shown_as === 'pdf' ? '#navpanes=0' : '');
      preview.appendChild(element);
    }
    preview.hidden = !element;
    part('no-preview').hidden = !!element;
    part('view').hidden = !element;
    part('view').href = work.file_url + '?view=1';
    dialog.querySelectorAll('[data-download]').forEach(function (link) { link.href = work.file_url; });
  }

  function open(id) {
    var work = works[id];
    current = id;
    dialog.querySelectorAll('[data-field]').forEach(function (node) {
      node.textContent = work[node.getAttribute('data-field')] || '';
    });
    part('points').textContent = text.points.replace('{points}', work.points);
    part('assignment').href = work.assignment_url;
    part('assignment').hidden = !work.assignment_url;
    part('not-final').hidden = work.final;
    // Course staff suggested a grade, and the person looking at it can make it count.
    part('suggested').hidden = !(work.final && work.state === 'needs_approval');
    part('suggested').textContent = text.suggested.replace('{score}', work.score);
    form.elements.version.value = work.version;
    form.elements.grade.value = work.score === null ? '' : work.score;
    form.elements.comment.value = work.comment || '';
    save.textContent = saveLabel(work);
    save.disabled = false;
    showError('');
    document.documentElement.style.overflow = 'hidden';
    dialog.showModal();
    // Only now, so that the PDF viewer starts in a frame that already has its size.
    showFile(work);
    form.elements.grade.focus();
    form.elements.grade.select();
  }

  function row(id) { return document.querySelector('tr[data-work="' + id + '"]'); }

  function saved(id, answer) {
    var work = works[id];
    ['state', 'state_label', 'score', 'comment', 'version'].forEach(function (key) { work[key] = answer[key]; });
    var line = row(id);
    var pill = line.querySelector('[data-state]');
    pill.className = 'ektu-log__pill ektu-grading__state ektu-log__pill--' + answer.state;
    pill.textContent = answer.state_label;
    line.classList.add('is-graded');
    line.querySelector('[data-open]').textContent = text.change;
    announce.textContent = work.learner + ': ' + answer.state_label;
    if (current === id) { dialog.close(); }
  }

  form.addEventListener('submit', function (event) {
    event.preventDefault();
    if (save.disabled) { return; }
    var id = current;
    var fields = new FormData(form);
    fields.set('csrfmiddlewaretoken', csrfToken());
    showError('');
    save.disabled = true;
    save.textContent = text.saving;
    fetch(works[id].grade_url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'X-Requested-With': 'XMLHttpRequest' },
      body: fields,
    }).then(function (response) {
      return response.json().then(function (answer) { return { ok: response.ok, answer: answer }; });
    }).then(function (result) {
      if (result.ok) { saved(id, result.answer); return; }
      throw new Error(result.answer.error || text.failed);
    }).catch(function (problem) {
      if (current !== id || !dialog.open) { return; }
      // A lost connection or a page instead of JSON has a message for developers, not for people.
      showError(problem instanceof TypeError || problem instanceof SyntaxError ? text.failed : problem.message);
      save.disabled = false;
      save.textContent = saveLabel(works[id]);
    });
  });

  dialog.addEventListener('close', function () {
    document.documentElement.style.overflow = '';
    preview.textContent = '';
    var line = current && row(current);
    current = null;
    if (line) { line.querySelector('[data-open]').focus(); }
  });

  part('close').addEventListener('click', function () { dialog.close(); });

  document.querySelectorAll('[data-open]').forEach(function (button) {
    button.addEventListener('click', function () { open(button.closest('tr').getAttribute('data-work')); });
  });
}());
