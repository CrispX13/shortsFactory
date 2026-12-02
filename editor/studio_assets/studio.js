"use strict";

const $ = id => document.getElementById(id);
const player = $("player");
const decisions = { draft: "Черновик", approved: "Одобрен", rejected: "Отклонён" };
const statuses = {
  new: "В очереди", processing: "Подготовка видео", transcribing: "Расшифровка речи",
  selecting: "Поиск фрагментов", rendering: "Рендер клипов", done: "Кандидаты готовы",
  failed: "Ошибка обработки", skipped: "Недостаточно материала",
};
let project, clip, mode, corrections, timer;
let videos = [], librarySignature = "", activeJob, pendingRequest = false, dirty = false;
let changingProject = 0;
let zoomed = true;
let cuts = [], framingEdits = [];
const deletedClips = [];
const frameModes = {wide: "Общий план", left: "Слева", center: "По центру", right: "Справа", stack: "Две панели"};

async function request(path, options) {
  const response = await fetch("/edit" + path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || data.detail || "Запрос не выполнен");
  return data;
}

function post(path, body) {
  return request(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

function formatTime(seconds) {
  const cs = Math.round(Math.max(0, seconds) * 100);
  const whole = Math.floor(cs / 100);
  return Math.floor(whole / 60) + ":" + String(whole % 60).padStart(2, "0") + "." +
    String(cs % 100).padStart(2, "0");
}

function message(element, value, error = false) {
  element.hidden = !value;
  element.textContent = value || "";
  element.classList.toggle("error", Boolean(value && error));
}

function mediaPath(id = null) {
  return "/edit/media/" + encodeURIComponent(project.id) + (id ? "/" + encodeURIComponent(id) : "");
}

function range() {
  const start = $("start").valueAsNumber;
  const end = $("end").valueAsNumber;
  return { start, end, valid: start >= 0 && end <= project.duration + 0.0005 &&
    end - start >= 0.5 && end - start <= 180 };
}

function refreshActions() {
  const busy = pendingRequest || Boolean(activeJob?.running);
  for (const button of $("clips").querySelectorAll(".clip-delete")) button.disabled = busy;
  $("undo-delete").disabled = busy;
  $("import-open").disabled = busy;
  $("retry").disabled = busy;
  $("new-clip").disabled = busy;
  for (const button of $("import-dialog").querySelectorAll('form button')) button.disabled = busy;
  if (!clip) return;
  const editable = !clip.uploaded && project.source && !busy;
  for (const input of $("editor").querySelectorAll("input, select")) input.disabled = !editable;
  for (const button of $("editor").querySelectorAll("#pace button, #shot-editor button")) button.disabled = !editable;
  $("render").disabled = !editable || !range().valid;
  $("approve").disabled = busy || dirty || !clip.rendered || clip.decision === "approved" || clip.uploaded;
  $("reject").disabled = busy || clip.decision === "rejected" || clip.uploaded;
  $("download").hidden = clip.decision !== "approved" || !clip.rendered || dirty;
  $("upload-youtube").disabled = busy || dirty || !clip.rendered || clip.decision !== "approved" || clip.uploaded;
  $("mark-start").disabled = !editable || mode !== "source" || !Number.isFinite(player.duration);
  $("mark-end").disabled = $("mark-start").disabled;
}

function projectStatus() {
  const entry = videos.find(video => video.id === project?.id);
  const status = entry && statuses[entry.status];
  message($("project-status"), entry?.error || status || "", entry?.status === "failed");
  const needsRetry = ["failed", "transcribing", "selecting", "rendering", "processing"].includes(entry?.status);
  $("retry").hidden = !needsRetry || !project?.source || Boolean(activeJob?.running);
  $("new-clip").hidden = !project?.source || !project?.duration;
}

function listClips() {
  const list = $("clips");
  list.replaceChildren();
  const items = project?.clips || [];
  $("clip-count").textContent = items.length || "";
  for (const item of items) {
    const button = document.createElement("button");
    const label = document.createElement("strong");
    const info = document.createElement("span");
    const status = document.createElement("span");
    label.textContent = item.title || "Фрагмент";
    info.textContent = formatTime(item.start_s) + " – " + formatTime(item.end_s);
    status.textContent = item.uploaded ? "Опубликован" : decisions[item.decision];
    status.className = "badge " + item.decision;
    button.className = "clip-row";
    button.type = "button";
    button.classList.toggle("selected", item.id === clip?.id);
    if (item.id === clip?.id) button.setAttribute("aria-current", "true");
    button.append(label, info, status);
    button.addEventListener("click", () => {
      if (item.id === clip?.id) return;
      if (item.id !== clip?.id && !confirmDiscard()) return;
      openClip(item);
    });
    const li = document.createElement("li");
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "clip-delete";
    remove.textContent = "Удалить";
    remove.setAttribute("aria-label", "Удалить клип «" + label.textContent + "»");
    remove.disabled = pendingRequest || Boolean(activeJob?.running);
    remove.addEventListener("click", () => removeClip(item));
    li.append(button, remove);
    list.append(li);
  }
}

function deletionNotice(text, error = false) {
  $("delete-notice").hidden = false;
  $("undo-delete").hidden = deletedClips.length === 0;
  message($("delete-message"), text, error);
}

async function removeClip(item) {
  if (item.id === clip?.id && !confirmDiscard()) return;
  const video = project.id;
  pendingRequest = true;
  refreshActions();
  try {
    await post("/api/delete-clip", {video, clip: item.id});
    deletedClips.push({video, clip: item.id, title: item.title});
    if (project?.id === video) {
      const index = project.clips.findIndex(entry => entry.id === item.id);
      project.clips = project.clips.filter(entry => entry.id !== item.id);
      if (clip?.id === item.id) openClip(project.clips[index] || project.clips[index - 1] || null);
      else listClips();
    }
    deletionNotice("Удалён клип «" + item.title + "»");
  } catch (error) {
    deletionNotice(error.message, true);
  } finally {
    pendingRequest = false;
    refreshActions();
  }
}

$("undo-delete").addEventListener("click", async () => {
  const item = deletedClips.at(-1);
  if (!item) return;
  pendingRequest = true;
  refreshActions();
  try {
    await post("/api/restore-clip", {video: item.video, clip: item.clip});
    deletedClips.pop();
    if (project?.id === item.video) {
      const fresh = await request("/api/projects/" + encodeURIComponent(item.video));
      if (project?.id === item.video) {
        project.clips = fresh.clips;
        if (clip) listClips();
        else openClip(project.clips.find(entry => entry.id === item.clip));
      }
    }
    deletionNotice("Возвращён клип «" + item.title + "»");
  } catch (error) {
    deletionNotice(error.message, true);
  } finally {
    pendingRequest = false;
    refreshActions();
  }
});

function confirmDiscard() {
  return !dirty || window.confirm("Сбросить несохранённые правки?");
}

function loadPlayer(view, reload = true) {
  mode = view;
  $("view-cut").setAttribute("aria-pressed", String(mode === "cut"));
  $("view-source").setAttribute("aria-pressed", String(mode === "source"));
  $("timeline").hidden = mode !== "source";
  $("viewport").classList.toggle("horizontal", mode === "source");
  $("player-error").hidden = true;
  if (reload) {
    player.pause();
    player.src = mediaPath(view === "cut" ? clip.id : null);
    player.load();
  }
  refreshActions();
}

function drawWords() {
  $("words").replaceChildren();
  if (!$("transcript").open) return;
  const { start, end, valid } = range();
  if (!valid) return;
  const words = project.words.map((word, i) => ({ ...word, i }))
    .filter(word => word.end > start && word.start < end);
  if (!words.length) {
    $("words").textContent = "Нет распознанных слов в этом диапазоне.";
    return;
  }
  const fragments = document.createDocumentFragment();
  for (const word of words) {
    const el = document.createElement("input");
    el.value = corrections[word.i] ?? word.word;
    el.size = Math.min(20, Math.max(el.value.length + 1, 3));
    el.maxLength = 120;
    el.setAttribute("aria-label", formatTime(word.start) + " " + word.word);
    el.title = formatTime(word.start);
    el.addEventListener("input", () => {
      if (el.value === word.word) delete corrections[word.i];
      else corrections[word.i] = el.value;
      markDirty();
    });
    fragments.append(el);
  }
  $("words").append(fragments);
  refreshActions();
}

function rangeChanged() {
  const { start, end, valid } = range();
  const removed = cuts.reduce((total, item) => total + item.end - item.start, 0);
  const estimate = valid && Number.isFinite(removed) ? Math.max(0, end - start - removed).toFixed(2) + " с после монтажа" : "";
  message($("cut-length"), estimate || "Проверьте границы клипа и вырезов.", !estimate);
  updateTimeline();
  drawWords();
  drawSuggestions();
  refreshActions();
}

function addInterval(items, bounds, framing = false) {
  if (items.length >= 24) return;
  items.push({ ...bounds, ...(framing ? {mode: "wide"} : {}) });
  drawIntervals();
  markDirty();
  rangeChanged();
}

function defaultInterval() {
  const {start, end} = range();
  const position = mode === "source" && Number.isFinite(player.currentTime) ? player.currentTime : start;
  const from = Math.max(start, Math.min(end - 0.1, position));
  return {start: +from.toFixed(3), end: +Math.min(end, from + 0.6).toFixed(3)};
}

function drawIntervals() {
  for (const [id, items, framing] of [["cuts", cuts, false], ["framing-edits", framingEdits, true]]) {
    const root = $(id);
    root.replaceChildren();
    items.forEach((item, index) => {
      const row = document.createElement("div");
      row.className = "segment-row";
      for (const [key, caption] of [["start", "От, с"], ["end", "До, с"]]) {
        const label = document.createElement("label");
        label.textContent = caption;
        const input = document.createElement("input");
        input.type = "number";
        input.step = "0.001";
        input.required = true;
        input.value = item[key];
        input.addEventListener("input", () => { item[key] = input.valueAsNumber; markDirty(); rangeChanged(); });
        label.append(input);
        row.append(label);
      }
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "×";
      remove.setAttribute("aria-label", "Убрать интервал");
      remove.onclick = () => { items.splice(index, 1); drawIntervals(); markDirty(); rangeChanged(); };
      row.append(remove);
      if (framing) {
        const select = document.createElement("select");
        select.setAttribute("aria-label", "Кадрирование этого интервала");
        for (const [value, name] of Object.entries(frameModes)) select.add(new Option(name, value));
        select.value = item.mode;
        select.onchange = () => { item.mode = select.value; markDirty(); };
        row.append(select);
      }
      root.append(row);
    });
  }
}

function drawSuggestions() {
  const {start, end, valid} = range();
  const pauses = $("pause-suggestions");
  const plans = $("shot-picks");
  pauses.replaceChildren();
  plans.replaceChildren();
  if (!valid) return;
  const words = project.words.filter(word => word.start >= start && word.end <= end && /[\p{L}\p{N}]/u.test(word.word));
  let shown = 0;
  for (let i = 1; i < words.length && shown < 5; i++) {
    const gap = words[i].start - words[i - 1].end;
    if (gap < 0.85) continue;
    const edit = {start: +(words[i - 1].end + 0.16).toFixed(3), end: +(words[i].start - 0.16).toFixed(3)};
    if (cuts.some(item => item.start < edit.end && item.end > edit.start)) continue;
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = "Сократить паузу в " + formatTime(edit.start);
    button.onclick = () => addInterval(cuts, edit);
    pauses.append(button);
    shown++;
  }
  for (const shot of clip.settings.shots || []) {
    if (shot.start < start - 0.013 || shot.end > end + 0.013 || shot.end - shot.start < 0.08) continue;
    const edit = {start: Math.max(start, shot.start), end: Math.min(end, shot.end)};
    if (framingEdits.some(item => item.start < edit.end && item.end > edit.start)) continue;
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = formatTime(edit.start) + " – " + formatTime(edit.end);
    button.onclick = () => {
      addInterval(framingEdits, edit, true);
      if (mode === "source" && Number.isFinite(player.duration)) player.currentTime = edit.start;
    };
    plans.append(button);
  }
}

function updateTimeline() {
  const { start, end, valid } = range();
  const seeker = $("seek");
  const min = valid && zoomed ? Math.max(0, start - 8) : 0;
  const max = valid && zoomed ? Math.min(project.duration, end + 8) : project.duration;
  seeker.min = min;
  seeker.max = max;
  seeker.value = mode === "source" && Number.isFinite(player.duration) ? player.currentTime : start;
  $("zoom-timeline").setAttribute("aria-pressed", String(zoomed));
  $("zoom-timeline").textContent = zoomed ? "Весь исходник" : "К отрезку";
}

function markDirty() {
  dirty = true;
  message($("edit-message"), "Есть правки. Примените их рендером.");
  refreshActions();
}

function openClip(item) {
  clip = item;
  dirty = false;
  zoomed = true;
  listClips();
  $("editor").hidden = $("view-toggle").hidden = !clip;
  $("viewport").hidden = !clip || !(project.source || clip.rendered);
  $("empty").hidden = !$("viewport").hidden;
  if (!clip) {
    $("stage-title").textContent = "Предпросмотр";
    $("timeline").hidden = $("player-error").hidden = true;
    player.removeAttribute("src");
    player.load();
    return;
  }
  corrections = { ...clip.settings.corrections };
  cuts = (clip.settings.cuts || []).map(item => ({...item}));
  framingEdits = (clip.settings.framing_edits || []).map(item => ({...item}));
  drawIntervals();
  $("stage-title").textContent = clip.title || "Предпросмотр";
  $("title").value = clip.title || "Фрагмент";
  $("start").value = +clip.start_s.toFixed(2);
  $("end").value = Math.min(+clip.end_s.toFixed(2), Math.floor(project.duration * 100) / 100);
  $("start").max = $("end").max = project.duration;
  $("seek").max = project.duration;
  $("source-duration").textContent = formatTime(project.duration);
  $("reframe").value = clip.settings.reframe || project.defaults.reframe;
  $("captions").value = clip.settings.captions || project.defaults.captions;
  $("banner").value = clip.settings.banner || "";
  $("banner-seconds").value = clip.settings.banner_seconds ?? 7;
  $("decision").textContent = clip.uploaded ? "Опубликован" : decisions[clip.decision];
  $("decision").className = "badge " + clip.decision;
  $("view-cut").disabled = !clip.rendered;
  $("view-source").disabled = !project.source;
  $("download").href = mediaPath(clip.id) + "?download=1";
  message($("reason"), clip.settings.reason);
  message($("edit-message"), project.source || clip.rendered ? "" : "Исходник не найден.");
  if (project.source || clip.rendered) loadPlayer(clip.rendered ? "cut" : "source");
  rangeChanged();
}

async function openProject(id, preferred) {
  const generation = ++changingProject;
  const result = id ? await request("/api/projects/" + encodeURIComponent(id)) : null;
  if (generation !== changingProject) return;
  project = result;
  $("project-list").value = id || "";
  const defaultClip = project?.clips.find(c => c.id === preferred) || project?.clips[0];
  openClip(defaultClip || null);
  projectStatus();
}

function updateLibrary(entries) {
  videos = entries;
  const signature = JSON.stringify(entries.map(row => [row.id, row.title]));
  if (signature !== librarySignature) {
    librarySignature = signature;
    const selector = $("project-list");
    selector.replaceChildren(new Option(entries.length ? "Выберите исходник" : "Пока нет видео", ""));
    for (const item of entries) selector.add(new Option(item.title || item.id, item.id));
    selector.value = project?.id || "";
  }
  projectStatus();
}

function displayJob(job) {
  activeJob = job;
  const text = job?.running
    ? Number.isFinite(job.progress) ? "Расшифровка речи · " + job.progress + "%" : job.label + "…"
    : job?.error || null;
  message($("job"), text, !job?.running && !!job?.error);
  refreshActions();
}

async function poll() {
  try {
    const { videos: entries, job } = await request("/api/library");
    const previous = activeJob;
    if (!pendingRequest) displayJob(job);
    updateLibrary(entries);
    if (!pendingRequest && job && !job.running && previous?.running && previous.id === job.id) {
      if (job.error) message($("edit-message"), job.error, true);
      if (job.video) await openProject(job.video, project?.id === job.video ? clip?.id : null);
    } else if (!project && entries.length) {
      const selected = new URLSearchParams(location.search);
      await openProject(entries.some(item => item.id === selected.get("video")) ? selected.get("video") : entries[0].id,
                        selected.get("clip"));
    }
  } catch (error) {
    message($("job"), error.message, true);
  } finally {
    timer = setTimeout(poll, 1700);
  }
}

async function submitJob(submit, errorArea, onSuccess) {
  pendingRequest = true;
  refreshActions();
  try {
    const data = await submit();
    displayJob(data.job);
    if (onSuccess) onSuccess();
  } catch (error) {
    message(errorArea, error.message, true);
  } finally {
    pendingRequest = false;
    refreshActions();
  }
}

$("project-list").addEventListener("change", async event => {
  if (!confirmDiscard()) {
    event.target.value = project?.id || "";
    return;
  }
  try { await openProject(event.target.value); }
  catch (error) { message($("project-status"), error.message, true); }
});

$("retry").addEventListener("click", () =>
  submitJob(() => post("/api/retry", { video: project.id }), $("project-status"))
);
$("new-clip").addEventListener("click", async () => {
  if (!confirmDiscard()) return;
  let position = mode === "source" ? player.currentTime : (clip?.start_s || 0) + player.currentTime;
  if (mode === "cut") {
    const savedCuts = [...(clip?.settings.cuts || [])].sort((a, b) => a.start - b.start);
    for (const cut of savedCuts) if (position >= cut.start) position += cut.end - cut.start;
  }
  pendingRequest = true;
  refreshActions();
  try {
    const data = await post("/api/new-clip", { video: project.id, position });
    await openProject(project.id, data.clip);
  } catch (error) {
    message($("project-status"), error.message, true);
  } finally {
    pendingRequest = false;
    refreshActions();
  }
});
$("view-cut").addEventListener("click", () => loadPlayer("cut"));
$("view-source").addEventListener("click", () => loadPlayer("source"));
$("zoom-timeline").addEventListener("click", () => { zoomed = !zoomed; updateTimeline(); });
$("seek").addEventListener("input", event => {
  if (mode === "source" && Number.isFinite(player.duration)) player.currentTime = +event.target.value;
});
player.addEventListener("loadedmetadata", () => {
  if (mode === "source" && range().valid) player.currentTime = range().start;
  refreshActions();
});
player.addEventListener("error", () => { if (clip?.id) $("player-error").hidden = false; });
player.addEventListener("timeupdate", () => {
  if (mode !== "source" || !clip) return;
  const now = player.currentTime;
  $("seek").value = now;
  $("playhead").textContent = formatTime(now);
  const { start, end, valid } = range();
  if (!player.paused && valid && $("skip-cuts").checked) {
    const cut = cuts.find(item => now >= item.start && now < item.end);
    if (cut) {
      player.currentTime = cut.end >= end && $("loop").checked ? start : cut.end;
      return;
    }
  }
  if (!player.paused && $("loop").checked && valid && (now > end || now < start)) player.currentTime = start;
});
for (const name of ["start", "end"]) {
  $("mark-" + name).addEventListener("click", () => {
    $(name).value = Math.floor(player.currentTime * 100) / 100;
    markDirty();
    rangeChanged();
  });
  $(name).addEventListener("input", () => { markDirty(); rangeChanged(); });
}
for (const id of ["title", "reframe", "captions", "banner", "banner-seconds"]) $(id).addEventListener("input", markDirty);
$("transcript").addEventListener("toggle", drawWords);
$("add-cut").addEventListener("click", () => addInterval(cuts, defaultInterval()));
$("add-framing").addEventListener("click", () => addInterval(framingEdits, defaultInterval(), true));

$("editor").addEventListener("submit", event => {
  event.preventDefault();
  const { start, end, valid } = range();
  if (!valid) return;
  submitJob(() => post("/api/render", {
    video: project.id, clip: clip.id, title: $("title").value,
    start, end, reframe: $("reframe").value, captions: $("captions").value,
    version: project.version, corrections, cuts, framing_edits: framingEdits,
    banner: $("banner").value, banner_seconds: $("banner-seconds").valueAsNumber,
  }), $("edit-message"), () => message($("edit-message"), "Рендер выполняется. Можно продолжать просмотр."));
});

$("upload-youtube").addEventListener("click", async () => {
  if (!window.confirm("Загрузить одобренный клип на подключённый YouTube-канал с видимостью из настроек автопилота?")) return;
  pendingRequest = true;
  refreshActions();
  try {
    const result = await post("/api/upload", {video: project.id, clip: clip.id});
    message($("edit-message"), "Загружено на YouTube: " + result.url);
    await openProject(project.id, clip.id);
  } catch (error) {
    message($("edit-message"), error.message, true);
  } finally {
    pendingRequest = false;
    refreshActions();
  }
});

for (const [id, decision] of [["approve", "approved"], ["reject", "rejected"]]) {
  $(id).addEventListener("click", async () => {
    if (!confirmDiscard()) return;
    pendingRequest = true;
    refreshActions();
    try {
      await post("/api/decision", { video: project.id, clip: clip.id, decision });
      await openProject(project.id, clip.id);
    } catch (error) {
      message($("edit-message"), error.message, true);
    } finally {
      pendingRequest = false;
      refreshActions();
    }
  });
}

$("import-open").addEventListener("click", () => {
  message($("import-error"), "");
  $("import-dialog").showModal();
});
$("close-import").addEventListener("click", () => $("import-dialog").close());
$("url-form").addEventListener("submit", event => {
  event.preventDefault();
  if (!confirmDiscard()) return;
  submitJob(() => post("/api/import", { url: $("import-url").value }), $("import-error"), () => {
    event.target.reset();
    $("import-dialog").close();
  });
});
$("file-form").addEventListener("submit", event => {
  event.preventDefault();
  if (!confirmDiscard()) return;
  const file = $("import-file").files[0];
  if (!file) return;
  message($("import-error"), "Копирование файла…");
  submitJob(() => request("/api/import-file?name=" + encodeURIComponent(file.name),
    { method: "POST", body: file }), $("import-error"), () => {
    event.target.reset();
    $("import-dialog").close();
  });
});

window.addEventListener("beforeunload", event => {
  clearTimeout(timer);
  if (dirty) event.preventDefault();
});
poll();
