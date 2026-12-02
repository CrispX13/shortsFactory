const $ = id => document.getElementById(id);
const escape = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let settings = {}, health = {}, ytStatus = {}, channels = [], selectedFile = null, selectedJob = null, jobs = [];
let detailSignature = '', listSignature = '', channelsSignature = '', activeTab = 'pipeline';
const labels = {queued:'В очереди',running:'В работе',done:'Готово',error:'Ошибка',cancelled:'Остановлено'};

async function api(url, options = {}) {
  const response = await fetch(url, options);
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail));
  return data;
}
function toast(message) { $('toast').textContent = message; $('toast').hidden = false; setTimeout(() => $('toast').hidden = true, 3800); }
function timecode(value) { const s = Math.floor(value); return `${Math.floor(s/3600) ? Math.floor(s/3600)+':' : ''}${String(Math.floor(s/60)%60).padStart(2,'0')}:${String(s%60).padStart(2,'0')}`; }
function fileURL(id, name, download = false) { return `/api/jobs/${id}/files/${encodeURIComponent(name)}${download ? '?download=true' : ''}`; }

function switchTab(tab) {
  activeTab = tab;
  $('tab-pipeline').hidden = tab !== 'pipeline';
  $('tab-autopilot').hidden = tab !== 'autopilot';
  $('nav-pipeline').classList.toggle('nav-active', tab === 'pipeline');
  $('nav-autopilot').classList.toggle('nav-active', tab === 'autopilot');
  $('breadcrumb-tab').textContent = tab === 'pipeline' ? 'Конвейер' : 'Автопилот YouTube';
  if (tab === 'autopilot') {
    loadChannels();
    loadYoutubeStatus();
  }
}

function qualityNote(clip) {
  const quality = clip.framing_quality;
  if (!quality) return '';
  if (quality.status === 'passed') return `<p class="layout-note">✓ ${quality.repaired ? 'Кадр исправлен и выборочно проверен' : 'Выборочная проверка кадра пройдена'}</p>`;
  return '<p class="warning">Есть неуверенные кадры — проверьте ролик перед публикацией.</p>';
}
function chooseFile(file) {
  selectedFile = file;
  $('file-name').textContent = file ? file.name : 'Перетащите видео сюда';
  $('file-note').textContent = file ? `${(file.size/1024/1024).toFixed(1)} МБ · готово к загрузке` : 'или нажмите, чтобы выбрать файл';
  $('upload-button').disabled = !file;
}
function layoutNote() {
  const notes = {smart:'Один герой — крупный план. Две группы — сверху и снизу. Если лица не найдены, сохраняем общий план.', blur:'Сохраняет всех участников и изображение на экране.', crop:'Заполняет экран. Объекты по краям исходника могут быть обрезаны.'};
  $('layout-note').textContent = notes[$('layout').value] || notes.blur;
}
async function loadSettings() {
  settings = await api('/api/settings');
  if (settings.supported_layouts?.includes('smart') && !$('layout').querySelector('option[value="smart"]')) {
    $('layout').add(new Option('По героям — авто / два плана', 'smart'), 0);
  }
  $('context').value = settings.context || '';
  if (![...$('max-clips').options].some(o => Number(o.value) === settings.max_clips)) $('max-clips').add(new Option(settings.max_clips, settings.max_clips));
  $('max-clips').value = settings.max_clips;
  $('layout').value = settings.layout;
  $('watch-folder').checked = Boolean(settings.watch_folder);
  $('context-banner').checked = Boolean(settings.context_banner);
  $('banner-seconds').value = String(settings.banner_seconds ?? 7);
  $('auto-watch-channels').checked = settings.auto_watch_channels !== false;
  const pollMin = String(settings.channel_poll_minutes ?? 10);
  if (![...$('channel-poll-minutes').options].some(o => o.value === pollMin)) $('channel-poll-minutes').add(new Option(`${pollMin} мин`, pollMin));
  $('channel-poll-minutes').value = pollMin;
  $('auto-upload-toggle').checked = Boolean(settings.auto_upload);
  $('upload-privacy').value = settings.upload_privacy || 'public';
  $('upload-title-suffix').value = settings.upload_title_suffix ?? ' #shorts';
  $('upload-tags').value = settings.upload_tags ?? 'shorts, нарезка, лучшее';
  $('yt-cookies-browser').value = settings.youtube_cookies_browser || '';
  layoutNote();
}
async function loadHealth() {
  try {
    health = await api('/api/health');
    const ready = health.ffmpeg && health.subtitles && health.asr && health.model_ready;
    $('health-pill').textContent = ready ? `● ${health.model_status}` : `○ ${!health.subtitles ? 'Нужен FFmpeg с субтитрами' : health.model_status}`;
    $('health-pill').classList.toggle('warn', !ready);
    $('health-pill').title = 'Whisper: ' + health.asr_model + '. При первом запуске потребуется загрузка модели.';
    const ytPill = $('yt-pill');
    ytPill.hidden = false;
    if (health.youtube_connected) {
      ytPill.textContent = `▶ YouTube: ${health.youtube_channel || 'подключён'}`;
      ytPill.classList.remove('warn');
    } else {
      ytPill.textContent = '○ YouTube не подключён';
      ytPill.classList.add('warn');
    }
    const badge = $('nav-channels-badge');
    if (health.channels_count > 0) {
      badge.textContent = String(health.channels_count);
      badge.hidden = false;
    } else {
      badge.hidden = true;
    }
  } catch {
    $('health-pill').textContent = '○ Нет соединения со студией';
    $('health-pill').classList.add('warn');
  }
}
function renderJobs() {
  const signature = JSON.stringify(jobs) + selectedJob;
  if (signature === listSignature) return;
  listSignature = signature;
  $('queue-count').textContent = jobs.length;
  if (!jobs.length) return;
  $('jobs').innerHTML = jobs.map(job => `<button class="job ${selectedJob === job.id ? 'selected' : ''}" data-job="${job.id}"><div class="job-top"><span class="job-name">${escape(job.name)}</span><span class="badge ${job.status}">${labels[job.status]}</span></div><div class="job-message">${escape(job.message)}</div><div class="progress"><div class="progress-fill" data-progress="${Math.max(0,Math.min(100,job.progress))}"></div></div><div class="job-meta">${new Date(job.created*1000).toLocaleString('ru-RU')} · ${job.options.max_clips} роликов максимум</div></button>`).join('');
  $('jobs').querySelectorAll('[data-progress]').forEach(element => element.style.width = element.dataset.progress + '%');
}
function clipYoutubeBlock(jobId, clip, index) {
  if (clip.youtube_url) {
    return `<a class="yt-published-link" href="${escape(clip.youtube_url)}" target="_blank" rel="noopener">▶ Открыть на YouTube ↗</a>`;
  }
  const err = clip.upload_error ? `<p class="error-text clip-err">${escape(clip.upload_error)}</p>` : '';
  return `${err}<button type="button" class="text-button clip-upload-btn" data-upload-job="${jobId}" data-upload-video="${escape(clip.editor_video || '')}" data-upload-clip="${escape(clip.editor_clip || '')}" data-upload-index="${clip.upload_index || index + 1}">↑ Загрузить на YouTube</button>`;
}
function renderDetail() {
  const job = jobs.find(j => j.id === selectedJob);
  if (!job) { $('detail').hidden = true; return; }
  const signature = JSON.stringify(job);
  if (signature === detailSignature) return;
  detailSignature = signature;
  $('detail').hidden = false;
  let body = `<div class="detail-header"><h2>${escape(job.result?.topic || job.name)}</h2><div class="detail-actions">`;
  if (['running','queued'].includes(job.status)) body += `<button class="secondary" data-action="cancel" data-id="${job.id}">Остановить</button>`;
  if (['error','cancelled'].includes(job.status)) body += `<button class="secondary" data-action="retry" data-id="${job.id}">Продолжить</button>`;
  if (job.result) body += `<a class="secondary" href="${fileURL(job.id,'manifest.json',true)}">Таймкоды и описания ↓</a><a class="secondary" href="${fileURL(job.id,'transcript.txt',true)}">Расшифровка ↓</a>`;
  body += '</div></div>';
  if (job.error) body += `<p class="error-text">${escape(job.error)}</p>`;
  if (!job.result) body += `<p class="detail-summary">${escape(job.message)}</p><p class="layout-note">При первом запуске загружается модель распознавания. Длинные записи обрабатываются по частям. Остановка во время ответа модели выполняется после текущего запроса.</p>`;
  else {
    body += `<p class="detail-summary">${escape(job.result.summary)}</p>`;
    body += (job.result.warnings || []).map(w => `<p class="warning">${escape(w)}</p>`).join('');
    body += '<div class="clips">' + job.result.clips.map((clip,index) => `<article class="clip"><video controls preload="metadata" playsinline src="${clip.media_url || fileURL(job.id,clip.file)}"></video><div class="clip-body"><div class="clip-meta">${String(index+1).padStart(2,'0')} / ${clip.duration.toFixed(1)} СЕК · ${timecode(clip.start)}–${timecode(clip.end)}</div><h3>${escape(clip.title)}</h3>${clip.banner ? `<p class="layout-note">Верхняя надпись: «${escape(clip.banner)}»</p>` : ''}${qualityNote(clip)}<p>${escape(clip.description)}</p><details><summary>Почему этот момент</summary><p>${escape(clip.reason)}</p></details><div class="clip-links">${clip.editor_url ? `<a href="${escape(clip.editor_url)}">Редактировать ✂</a><button type="button" class="text-button" data-delete-video="${escape(clip.editor_video)}" data-delete-clip="${escape(clip.editor_clip)}">Удалить</button>` : ''}<a href="${clip.media_url ? clip.media_url + '?download=true' : fileURL(job.id,clip.file,true)}">Скачать MP4 ↓</a>${clip.subtitles ? `<a href="${fileURL(job.id,clip.subtitles,true)}">SRT ↓</a>` : ''}</div><div class="clip-yt">${clipYoutubeBlock(job.id, clip, index)}</div></div></article>`).join('') + '</div>';
  }
  $('detail').innerHTML = body;
}

// --------------------- Автопилот: каналы и YouTube ---------------------
function renderChannels() {
  const sig = JSON.stringify(channels);
  if (sig === channelsSignature) return;
  channelsSignature = sig;
  $('channels-count').textContent = channels.length;
  const badge = $('nav-channels-badge');
  badge.textContent = String(channels.length);
  badge.hidden = channels.length === 0;
  if (!channels.length) {
    $('channels-list').innerHTML = '<div class="empty compact"><span>▤</span><h3>Каналы не добавлены</h3><p>Вставьте ссылки на 3–5 каналов выше — система начнёт следить за ними.</p></div>';
    return;
  }
  $('channels-list').innerHTML = channels.map(ch => {
    const checkedAt = ch.last_checked ? new Date(ch.last_checked * 1000).toLocaleString('ru-RU') : 'ещё не проверялся';
    const lastVid = ch.last_video_title ? `Последнее: ${escape(ch.last_video_title)}` : 'Видео пока не найдены';
    const err = ch.last_error ? `<div class="error-text mt-6">${escape(ch.last_error)}</div>` : '';
    return `<div class="channel-item" data-channel="${escape(ch.id)}">
      <div class="channel-top">
        <a class="channel-name" href="${escape(ch.url)}" target="_blank" rel="noopener">${escape(ch.name)} ↗</a>
        <div class="channel-right">
          <label class="toggle" title="Включить / приостановить отслеживание">
            <input type="checkbox" data-ch-toggle="${escape(ch.id)}" ${ch.enabled ? 'checked' : ''}><span></span>
          </label>
          <button type="button" class="icon-button small-del" data-ch-delete="${escape(ch.id)}" title="Удалить канал">×</button>
        </div>
      </div>
      <div class="channel-meta">${lastVid}</div>
      <div class="channel-sub">Проверка: ${checkedAt} · в очереди/обработано: ${ch.queued_count || 0}</div>
      ${err}
    </div>`;
  }).join('');
}

async function loadChannels() {
  try {
    channels = await api('/api/channels');
    renderChannels();
  } catch { /* ignore transient */ }
}

function renderYoutubeStatus() {
  const s = ytStatus;
  const badge = $('yt-badge');
  const secBadge = $('yt-secret-badge');
  secBadge.textContent = s.has_client_secret ? 'Загружен ✓' : 'Не загружен';
  secBadge.classList.toggle('running', Boolean(s.has_client_secret));

  if (s.connected) {
    badge.textContent = 'Подключён ✓';
    badge.classList.add('running');
    badge.classList.remove('error');
    const title = escape(s.channel_title || 'Мой YouTube-канал');
    const link = s.channel_url ? `<a class="accent-link" href="${escape(s.channel_url)}" target="_blank" rel="noopener">${title} ↗</a>` : title;
    $('yt-account-info').innerHTML = `<strong>Канал подключён: ${link}</strong><p>Новые ролики готовы к автоматической публикации через YouTube Data API v3.</p>`;
    $('yt-connect-btn').textContent = 'Переподключить другой YouTube-канал ↗';
    $('yt-disconnect-btn').hidden = false;
  } else if (s.auth_in_progress) {
    badge.textContent = 'Ожидаем вход…';
    badge.classList.remove('running');
    $('yt-account-info').innerHTML = '<strong>Идёт авторизация в Google…</strong><p>Подтвердите доступ к YouTube в открывшейся вкладке браузера.</p>';
    $('yt-disconnect-btn').hidden = true;
  } else {
    badge.textContent = 'Не подключён';
    badge.classList.remove('running');
    $('yt-account-info').innerHTML = '<strong>YouTube-канал не подключён</strong><p>Загрузите <code>client_secret.json</code> и нажмите «Войти в мой YouTube-канал».</p>';
    $('yt-connect-btn').textContent = 'Войти в мой YouTube-канал (Google) ↗';
    $('yt-disconnect-btn').hidden = true;
  }

  const linkBox = $('yt-auth-link-box');
  if (s.auth_in_progress && s.auth_url) {
    linkBox.hidden = false;
    linkBox.innerHTML = `<div>Окно входа открыто. Если не открылось: <a href="${escape(s.auth_url)}" target="_blank" rel="noopener">Открыть страницу входа Google ↗</a></div>
      <div class="url-inline mt-6">
        <input id="yt-manual-code" placeholder="Если из-за VPN редирект завис — вставьте адрес страницы http://127.0.0.1:.../?code=...">
        <button id="yt-manual-submit" class="secondary" type="button">Подтвердить</button>
      </div>`;
  } else if (s.auth_error) {
    linkBox.hidden = false;
    linkBox.innerHTML = `<span class="error-text">${escape(s.auth_error)}</span>`;
  } else {
    linkBox.hidden = true;
    linkBox.innerHTML = '';
  }
}

async function loadYoutubeStatus() {
  try {
    ytStatus = await api('/api/youtube/status');
    renderYoutubeStatus();
  } catch { /* ignore */ }
}

let refreshing = false;
async function refresh() {
  if (refreshing) return;
  refreshing = true;
  try {
    jobs = await api('/api/jobs', {signal: AbortSignal.timeout(8000)});
    if (!selectedJob && jobs.length) selectedJob = jobs[0].id;
    renderJobs(); renderDetail();
    if (activeTab === 'autopilot') {
      await loadChannels();
      if (ytStatus.auth_in_progress) {
        await loadYoutubeStatus();
        await loadHealth();
      }
    }
  } catch { /* Health check communicates connection loss without disrupting playback. */ }
  finally { refreshing = false; }
}

// --------------------- Обработчики событий ---------------------
$('nav-pipeline').addEventListener('click', () => switchTab('pipeline'));
$('nav-autopilot').addEventListener('click', () => switchTab('autopilot'));
$('yt-pill').addEventListener('click', () => switchTab('autopilot'));

$('file-input').addEventListener('change', event => chooseFile(event.target.files[0]));
$('dropzone').addEventListener('keydown', event => { if (['Enter',' '].includes(event.key)) { event.preventDefault(); $('file-input').click(); } });
for (const eventName of ['dragenter','dragover']) $('dropzone').addEventListener(eventName, event => { event.preventDefault(); $('dropzone').classList.add('drag'); });
for (const eventName of ['dragleave','drop']) $('dropzone').addEventListener(eventName, event => { event.preventDefault(); $('dropzone').classList.remove('drag'); });
$('dropzone').addEventListener('drop', event => chooseFile(event.dataTransfer.files[0]));
$('layout').addEventListener('change', layoutNote);

$('video-url-button').addEventListener('click', async () => {
  const url = $('video-url-input').value.trim();
  if (!url) { toast('Вставьте ссылку на видео YouTube'); return; }
  $('video-url-button').disabled = true;
  $('upload-status').textContent = 'Ставим YouTube-видео в очередь…';
  try {
    const options = {
      context: $('context').value,
      max_clips: Number($('max-clips').value),
      layout: $('layout').value,
      context_banner: $('context-banner').checked,
      banner_seconds: Number($('banner-seconds').value),
    };
    const res = await api('/api/jobs/url', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({url, options}),
    });
    selectedJob = res.id; detailSignature = '';
    $('video-url-input').value = '';
    $('upload-status').textContent = 'Видео добавлено в очередь на скачивание и обработку.';
    await refresh();
  } catch (error) {
    $('upload-status').textContent = error.message;
  } finally {
    $('video-url-button').disabled = false;
  }
});

$('upload-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (!selectedFile) return;
  const options = {context:$('context').value,max_clips:Number($('max-clips').value),layout:$('layout').value,context_banner:$('context-banner').checked,banner_seconds:Number($('banner-seconds').value)};
  $('upload-button').disabled = true; $('file-input').disabled = true;
  $('upload-status').textContent = 'Загружаем видео…';
  const data = new FormData(); data.append('file',selectedFile); data.append('options',JSON.stringify(options));
  try {
    const result = await new Promise((resolve,reject) => {
      const xhr = new XMLHttpRequest(); xhr.open('POST','/api/jobs');
      xhr.upload.onprogress = e => { if(e.lengthComputable) $('upload-status').textContent = `Загрузка: ${Math.round(100*e.loaded/e.total)}%`; };
      xhr.onload = () => { try { const r=JSON.parse(xhr.responseText); xhr.status<300 ? resolve(r) : reject(new Error(typeof r.detail==='string' ? r.detail : JSON.stringify(r.detail))); } catch {reject(new Error('Не удалось прочитать ответ сервера'));} };
      xhr.onerror = () => reject(new Error('Не удалось загрузить видео. Проверьте, что студия запущена.'));
      xhr.send(data);
    });
    selectedJob = result.id; detailSignature = ''; chooseFile(null); $('file-input').value = '';
    $('upload-status').textContent = 'Видео принято. Обработка продолжится, даже если закрыть страницу.';
    await refresh();
  } catch(error) { $('upload-status').textContent = error.message; $('upload-button').disabled = false; }
  finally { $('file-input').disabled = false; }
});

$('jobs').addEventListener('click', event => { const button=event.target.closest('[data-job]'); if(button) {selectedJob=button.dataset.job; detailSignature='';renderJobs();renderDetail();} });
$('detail').addEventListener('click', async event => {
  const remove = event.target.closest('[data-delete-clip]');
  if (remove) {
    remove.disabled = true;
    try {
      await api('/edit/api/delete-clip', {method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({video:remove.dataset.deleteVideo, clip:remove.dataset.deleteClip})});
      const undo = $('undo-clip');
      undo.dataset.video = remove.dataset.deleteVideo;
      undo.dataset.clip = remove.dataset.deleteClip;
      undo.hidden = false;
      toast('Клип удалён из списка.');
      detailSignature = '';
      await refresh();
    } catch (error) { toast(error.message); remove.disabled = false; }
    return;
  }
  const upBtn = event.target.closest('[data-upload-job]');
  if (upBtn) {
    upBtn.disabled = true;
    const prevText = upBtn.textContent;
    upBtn.textContent = 'Загружаем на YouTube…';
    try {
      const res = upBtn.dataset.uploadVideo
        ? await api('/edit/api/upload', {method:'POST', headers:{'Content-Type':'application/json'},
            body:JSON.stringify({video:upBtn.dataset.uploadVideo, clip:upBtn.dataset.uploadClip})})
        : await api(`/api/jobs/${upBtn.dataset.uploadJob}/clips/${upBtn.dataset.uploadIndex}/upload`, {method: 'POST'});
      toast(`Опубликовано: ${res.url}`);
      detailSignature = '';
      await refresh();
    } catch (error) {
      toast(error.message);
      upBtn.textContent = prevText;
      upBtn.disabled = false;
    }
    return;
  }
  const button = event.target.closest('[data-action]');
  if (!button) return;
  try { await api(`/api/jobs/${button.dataset.id}/${button.dataset.action}`, {method:'POST'}); await refresh(); }
  catch (error) { toast(error.message); }
});

$('undo-clip').addEventListener('click', async () => {
  const button = $('undo-clip');
  button.disabled = true;
  try {
    await api('/edit/api/restore-clip', {method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({video:button.dataset.video, clip:button.dataset.clip})});
    button.hidden = true;
    detailSignature = '';
    await refresh();
  } catch (error) { toast(error.message); }
  finally { button.disabled = false; }
});

$('watch-folder').addEventListener('change', async () => { try { settings=await api('/api/settings',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({watch_folder:$('watch-folder').checked,context:$('context').value,max_clips:Number($('max-clips').value),layout:$('layout').value,context_banner:$('context-banner').checked,banner_seconds:Number($('banner-seconds').value)})});toast('Настройки папки сохранены'); } catch(error) { $('watch-folder').checked=!$('watch-folder').checked;toast(error.message);} });
async function saveBannerToggle() {
  try {
    settings = await api('/api/settings', {
      method: 'PUT',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        context_banner: $('context-banner').checked,
        banner_seconds: Number($('banner-seconds').value),
        context: $('context').value,
        max_clips: Number($('max-clips').value),
        layout: $('layout').value
      })
    });
    toast($('context-banner').checked ? 'Верхняя надпись-контекст включена' : 'Верхняя надпись-контекст выключена');
  } catch (error) {
    toast(error.message);
  }
}
$('context-banner').addEventListener('change', saveBannerToggle);
$('banner-seconds').addEventListener('change', saveBannerToggle);
$('copy-incoming').addEventListener('click', async () => { try { await navigator.clipboard.writeText(health.incoming);toast('Путь к incoming скопирован');} catch {toast(health.incoming || 'Папка incoming рядом с start.cmd');} });

// Каналы-доноры
$('channels-add-form').addEventListener('submit', async event => {
  event.preventDefault();
  const raw = $('channel-urls-input').value.trim();
  if (!raw) return;
  $('channels-add-button').disabled = true;
  $('channels-status').textContent = 'Проверяем каналы и забираем последние видео…';
  try {
    const res = await api('/api/channels', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({urls: raw, process_latest: true}),
    });
    channels = res.channels || [];
    channelsSignature = '';
    renderChannels();
    $('channel-urls-input').value = '';
    const errMsg = res.errors?.length ? ` (ошибок: ${res.errors.length}: ${res.errors[0].error})` : '';
    $('channels-status').textContent = `Добавлено каналов: ${res.added.length}. Поставлено в очередь последних видео: ${res.queued}.${errMsg}`;
    toast(`Каналы добавлены, в очереди видео: ${res.queued}`);
    await Promise.all([refresh(), loadHealth()]);
  } catch (error) {
    $('channels-status').textContent = error.message;
  } finally {
    $('channels-add-button').disabled = false;
  }
});

$('channels-list').addEventListener('change', async event => {
  const input = event.target.closest('[data-ch-toggle]');
  if (!input) return;
  try {
    await api(`/api/channels/${encodeURIComponent(input.dataset.chToggle)}`, {
      method: 'PATCH',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({enabled: input.checked}),
    });
    toast(input.checked ? 'Отслеживание канала включено' : 'Отслеживание канала приостановлено');
    await loadChannels();
  } catch (error) {
    input.checked = !input.checked;
    toast(error.message);
  }
});

$('channels-list').addEventListener('click', async event => {
  const btn = event.target.closest('[data-ch-delete]');
  if (!btn) return;
  try {
    await api(`/api/channels/${encodeURIComponent(btn.dataset.chDelete)}`, {method: 'DELETE'});
    toast('Канал удалён из отслеживания');
    await Promise.all([loadChannels(), loadHealth()]);
  } catch (error) {
    toast(error.message);
  }
});

$('poll-channels-now').addEventListener('click', async () => {
  const btn = $('poll-channels-now');
  btn.disabled = true;
  btn.textContent = 'Проверяем…';
  try {
    const res = await api('/api/channels/poll', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
    toast(`Проверено каналов: ${res.checked}. Найдено новых видео: ${res.queued}`);
    await Promise.all([loadChannels(), refresh()]);
  } catch (error) {
    toast(error.message);
  } finally {
    btn.textContent = 'Проверить сейчас ↻';
    btn.disabled = false;
  }
});

async function saveWatcherSettings() {
  try {
    settings = await api('/api/settings', {
      method: 'PUT',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        auto_watch_channels: $('auto-watch-channels').checked,
        channel_poll_minutes: Number($('channel-poll-minutes').value),
      }),
    });
    toast('Настройки опроса каналов сохранены');
  } catch (error) {
    toast(error.message);
  }
}
$('auto-watch-channels').addEventListener('change', saveWatcherSettings);
$('channel-poll-minutes').addEventListener('change', saveWatcherSettings);

// Подключение своего YouTube-канала
$('yt-secret-btn').addEventListener('click', () => $('yt-secret-file').click());
$('yt-secret-file').addEventListener('change', async event => {
  const file = event.target.files[0];
  if (!file) return;
  const fd = new FormData();
  fd.append('file', file);
  try {
    ytStatus = await api('/api/youtube/client-secret', {method: 'POST', body: fd});
    renderYoutubeStatus();
    toast('Файл client_secret.json загружен! Теперь нажмите «Войти в мой YouTube-канал».');
  } catch (error) {
    toast(error.message);
  } finally {
    $('yt-secret-file').value = '';
  }
});

$('yt-connect-btn').addEventListener('click', async () => {
  const popup = window.open('about:blank', '_blank');
  try {
    ytStatus = await api('/api/youtube/connect', {method: 'POST'});
    renderYoutubeStatus();
    if (ytStatus.auth_url) {
      if (popup) { popup.opener = null; popup.location.href = ytStatus.auth_url; }
      else window.open(ytStatus.auth_url, '_blank', 'noopener');
    } else if (popup) {
      popup.close();
    }
    toast('Подтвердите вход в открывшейся вкладке Google');
  } catch (error) {
    if (popup) popup.close();
    toast(error.message);
  }
});

$('yt-auth-link-box').addEventListener('click', async event => {
  const btn = event.target.closest('#yt-manual-submit');
  if (!btn) return;
  const val = $('yt-manual-code')?.value?.trim();
  if (!val) { toast('Вставьте ссылку после входа Google'); return; }
  btn.disabled = true;
  try {
    ytStatus = await api('/api/youtube/complete', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({url: val}),
    });
    renderYoutubeStatus();
    await loadHealth();
    toast('YouTube-канал успешно подключён!');
  } catch (error) {
    toast(error.message);
  } finally {
    btn.disabled = false;
  }
});

$('yt-disconnect-btn').addEventListener('click', async () => {
  try {
    ytStatus = await api('/api/youtube/disconnect', {method: 'POST'});
    renderYoutubeStatus();
    await loadHealth();
    toast('YouTube-канал отключён');
  } catch (error) {
    toast(error.message);
  }
});

$('upload-settings-form').addEventListener('submit', async event => {
  event.preventDefault();
  $('upload-settings-status').textContent = '';
  try {
    settings = await api('/api/settings', {
      method: 'PUT',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        auto_upload: $('auto-upload-toggle').checked,
        upload_privacy: $('upload-privacy').value,
        upload_title_suffix: $('upload-title-suffix').value,
        upload_tags: $('upload-tags').value,
        youtube_cookies_browser: $('yt-cookies-browser').value,
        auto_watch_channels: $('auto-watch-channels').checked,
        channel_poll_minutes: Number($('channel-poll-minutes').value),
      }),
    });
    toast('Настройки автопилота сохранены');
  } catch (error) {
    $('upload-settings-status').textContent = error.message;
  }
});

// Диалог настроек модели
function providerFields() {
  const provider = $('provider').value;
  $('key-field').hidden = provider !== 'openai';
  for (const id of ['base-url', 'model']) $(id).closest('.field').hidden = provider === 'heuristic';
}
$('open-settings').addEventListener('click', () => {
  for(const [id,key] of [['provider','provider'],['base-url','base_url'],['model','model'],['asr-model','asr_model'],['device','device'],['language','language']]) $(id).value=settings[key];
  $('settings-context-banner').checked = Boolean($('context-banner').checked);
  $('settings-banner-seconds').value = $('banner-seconds').value;
  $('api-key').value=''; $('api-key').placeholder=settings.has_api_key?'Ключ сохранён. Оставьте пустым, чтобы сохранить его.':'Ключ сервиса';
  $('settings-status').textContent='';providerFields();$('settings-dialog').showModal();
});
$('close-settings').addEventListener('click', () => $('settings-dialog').close());
$('provider').addEventListener('change', () => { providerFields(); if($('provider').value==='ollama') {$('base-url').value='http://127.0.0.1:11434';$('model').value='qwen3:8b';} else if($('provider').value==='openai') {$('base-url').value='https://api.openai.com/v1';$('model').value='';} else { $('base-url').value='http://127.0.0.1:11434'; $('model').value='qwen3:8b'; } });
$('settings-form').addEventListener('submit', async event => {
  event.preventDefault();
  $('context-banner').checked = $('settings-context-banner').checked;
  $('banner-seconds').value = $('settings-banner-seconds').value;
  const payload={context:$('context').value,max_clips:Number($('max-clips').value),layout:$('layout').value,context_banner:$('settings-context-banner').checked,banner_seconds:Number($('settings-banner-seconds').value)};
  for(const [id,key] of [['provider','provider'],['base-url','base_url'],['model','model'],['api-key','api_key'],['asr-model','asr_model'],['device','device'],['language','language']]) payload[key]=$(id).value;
  try {settings=await api('/api/settings',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});$('api-key').value='';$('settings-dialog').close();toast('Настройки сохранены');await loadHealth();}
  catch(error) {$('settings-status').textContent=error.message;}
});

(async () => {
  try {
    await loadSettings();
    await Promise.all([loadHealth(), refresh(), loadChannels(), loadYoutubeStatus()]);
  } catch (error) {
    toast(error.message);
  }
  setInterval(refresh, 2500);
  setInterval(loadHealth, 25000);
})();
