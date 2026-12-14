/* رقم الإصدار: يتغير مع كل تحديث، ويظهر فوق اسم الموقع */
const APP_VERSION = "10";
const $ = (id) => document.getElementById(id);
const isIOS = /iPad|iPhone|iPod/.test(navigator.userAgent) ||
  (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);

const ui = {
  form: $("form"), url: $("url"), clear: $("clear"), go: $("go"), goLabel: $("goLabel"),
  inputCard: $("inputCard"), statusCard: $("statusCard"), resultCard: $("resultCard"), errorCard: $("errorCard"),
  stageText: $("stageText"), stageSub: $("stageSub"), pct: $("pct"), bar: document.querySelector(".bar"), barFill: $("barFill"),
  save: $("save"), saveLabel: $("saveLabel"), saveHint: $("saveHint"),
};

let mode = localStorage.getItem("mode") || "video";
let current = null;      // آخر طلب مكتمل
let readyFiles = null;   // ملفات جاهزة للمشاركة (آيفون)
let pollTimer = null;
let lastUrl = "";

/* ---------- أدوات ---------- */
const URL_RE = /https?:\/\/[^\s<>"']+/i;
const findUrl = (t) => (t || "").match(URL_RE)?.[0]?.replace(/[).,،]+$/, "") || "";

function fmtSize(b) {
  if (!b) return "—";
  const u = ["B", "KB", "MB", "GB"];
  let i = 0;
  while (b >= 1024 && i < u.length - 1) { b /= 1024; i++; }
  return `${b.toFixed(b < 10 && i > 1 ? 2 : 1)} ${u[i]}`;
}
function fmtDur(s) {
  if (!s) return "";
  s = Math.round(s);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  return (h ? `${h}:${String(m).padStart(2, "0")}` : m) + ":" + String(r).padStart(2, "0");
}
function show(card) {
  for (const c of [ui.statusCard, ui.resultCard, ui.errorCard]) c.hidden = c !== card;
  ui.inputCard.hidden = card === ui.statusCard || card === ui.resultCard;
}

/* ---------- الوضع: فيديو / صوت ---------- */
function setMode(m) {
  mode = m;
  localStorage.setItem("mode", m);
  document.querySelectorAll(".mode button").forEach((b) => {
    const on = b.dataset.mode === m;
    b.classList.toggle("on", on);
    b.setAttribute("aria-checked", on);
  });
}
document.querySelectorAll(".mode button").forEach((b) => b.addEventListener("click", () => setMode(b.dataset.mode)));
setMode(mode);

/* ---------- الإدخال ---------- */
function syncInput() {
  const has = ui.url.value.trim().length > 0;
  ui.clear.hidden = !has;
  $("paste").hidden = has;
  ui.goLabel.textContent = has ? "حمّل الآن" : "الصق وحمّل";
}

/* زر اللصق: ضغطة وحدة تلصق الرابط المنسوخ وتبدأ التحميل */
async function pasteAndGo() {
  let text = "";
  try { text = await navigator.clipboard.readText(); } catch { /* المتصفح رفض */ }
  const url = findUrl(text);
  if (!url) {
    ui.url.focus();
    ui.url.placeholder = text ? "المنسوخ مو رابط، انسخ رابط المقطع" : "انسخ الرابط أولاً، أو الصقه هنا";
    return;
  }
  ui.url.value = url;
  syncInput();
  start(url);
}
$("paste").addEventListener("click", pasteAndGo);
ui.url.addEventListener("input", syncInput);
ui.url.addEventListener("paste", () => setTimeout(() => {
  if (findUrl(ui.url.value)) start(ui.url.value);   // اللصق يبدأ التحميل مباشرة
}, 0));
ui.clear.addEventListener("click", () => { ui.url.value = ""; syncInput(); ui.url.focus(); });

ui.form.addEventListener("submit", async (e) => {
  e.preventDefault();
  let text = ui.url.value.trim();
  if (!text && navigator.clipboard?.readText) {
    try { text = await navigator.clipboard.readText(); } catch { /* رفض الإذن */ }
  }
  if (!findUrl(text)) {
    ui.url.focus();
    ui.url.placeholder = "انسخ رابط المقطع أولاً ثم الصقه هنا";
    return;
  }
  ui.url.value = findUrl(text);
  syncInput();
  start(text);
});

/* ---------- التحميل ---------- */
const STAGES = {
  queued: ["في الانتظار…", "يبدأ خلال ثواني"],
  analyzing: ["جاري التحليل…", "نختار أعلى جودة متاحة"],
  downloading: ["جاري التحميل…", ""],
  merging: ["دمج الصورة والصوت…", "آخر خطوة"],
  converting: ["تحويل لصيغة تشتغل على الآيفون…", "ممكن ياخذ شوي حسب طول المقطع"],
};

async function start(text) {
  const url = findUrl(text);
  if (!url) return;
  lastUrl = url;
  clearTimeout(pollTimer);
  readyFiles = null;
  current = null;
  clearTimeout(homeTimer);
  stopPlayers();
  renderStage({ stage: "analyzing" });
  show(ui.statusCard);
  try {
    const r = await fetch("/api/jobs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url, mode, compat: isIOS }),
    });
    if (!r.ok) throw new Error((await r.json()).detail || "الرابط غير صحيح");
    const { id } = await r.json();
    poll(id);
  } catch (err) {
    fail(err.message || "تعذّر الاتصال بالخادم");
  }
}

async function poll(id) {
  try {
    const r = await fetch(`/api/jobs/${id}`, { cache: "no-store" });
    if (!r.ok) throw new Error((await r.json()).detail);
    const job = await r.json();
    if (job.stage === "done") return done(job);
    if (job.stage === "error") return fail(job.error, job.detail);
    renderStage(job);
  } catch (err) {
    return fail(err.message || "انقطع الاتصال");
  }
  pollTimer = setTimeout(() => poll(id), 300);
}

function renderStage(job) {
  const [title, sub] = STAGES[job.stage] || STAGES.analyzing;
  ui.stageText.textContent = title;
  let subText = sub;
  if (job.stage === "downloading") {
    const part = { audio: "الصوت", image: "الصور" }[job.part] || "الفيديو";
    const speed = job.speed ? ` · ${fmtSize(job.speed)}/ث` : "";
    subText = `${part}${speed}`;
  }
  ui.stageSub.textContent = subText;
  const p = job.stage === "downloading" && job.progress != null ? job.progress : null;
  ui.pct.textContent = p != null ? `${Math.floor(p)}%` : "";
  ui.bar.classList.toggle("indeterminate", p == null);
  ui.barFill.style.width = p != null ? `${p}%` : "";
}

function stopPlayers() {
  for (const el of [$("player"), $("audioPlayer"), ...document.querySelectorAll(".gallery video")]) {
    el.pause(); el.removeAttribute("src"); el.load();
  }
}

/* المعاينة: المقطع نفسه يشتغل داخل الموقع بدل الصورة */
function setupPreview(job) {
  const box = $("thumbBox"), player = $("player"), audio = $("audioPlayer");
  const items = job.items || [];
  const it = items[0] || {};
  box.classList.remove("playing", "audio");
  player.hidden = audio.hidden = true;
  if (items.length !== 1 || it.kind === "image") return;
  box.hidden = false;
  if (it.kind === "audio") {
    box.classList.add("audio");
    audio.src = fileUrl(job, 0, true);
    audio.hidden = false;
    $("thumbBox").querySelector("#thumb").hidden = !job.thumbnail;
    return;
  }
  const w = it.width || job.width, h = it.height || job.height;
  box.style.setProperty("--ar", w && h ? `${w} / ${h}` : "16 / 9");
  // المقاطع العمودية ما تاخذ عرض الشاشة كامل عشان ما تطلع طويلة مرة
  box.style.maxWidth = w && h && h > w ? `calc(70vh * ${w} / ${h})` : "";
  box.classList.add("playing");
  if (job.thumbnail) player.poster = job.thumbnail; else player.removeAttribute("poster");
  player.src = fileUrl(job, 0, true);
  player.hidden = false;
}

const fileUrl = (job, i, inline) => `/api/file/${job.id}/${i}${inline ? "?inline=1" : ""}`;

function renderGallery(job) {
  const g = $("gallery");
  const items = job.items || [];
  const showGallery = items.length > 1 || items.some((it) => it.kind === "image");
  g.hidden = !showGallery;
  $("thumbBox").hidden = showGallery || !job.thumbnail;
  g.className = "gallery" + (items.length === 1 ? " one" : items.length === 2 ? " two" : "");
  g.innerHTML = "";
  if (!showGallery) return;
  items.forEach((it, i) => {
    const fig = document.createElement("figure");
    const media = document.createElement(it.kind === "video" ? "video" : "img");
    media.src = fileUrl(job, i, true);
    if (it.kind === "video") { media.controls = true; media.playsInline = true; media.preload = "metadata"; }
    else { media.loading = "lazy"; media.alt = ""; }
    fig.appendChild(media);
    if (it.kind === "video") fig.classList.add("vid");
    const cap = document.createElement("figcaption");
    const q = document.createElement("span"); q.textContent = it.quality || "";
    const sz = document.createElement("span"); sz.textContent = fmtSize(it.size);
    cap.append(q, sz);
    fig.appendChild(cap);
    g.appendChild(fig);
  });
}

function done(job, files = null) {
  current = job;
  const items = job.items || [];
  const multi = items.length > 1;
  $("thumb").src = job.thumbnail || "";
  renderGallery(job);
  setupPreview(job);
  $("dur").hidden = !job.duration;
  $("dur").textContent = fmtDur(job.duration);
  $("platform").textContent = job.platform || "";
  $("title").textContent = job.title || "منشور";
  $("quality").textContent = job.quality || "—";
  $("size").textContent = fmtSize(job.size);

  const isAudio = job.mode === "audio";
  // للمنشورات المتعددة نعرض أعلى دقة بين العناصر
  const best = items.reduce((b, it) => ((it.width || 0) * (it.height || 0) > (b.width || 0) * (b.height || 0) ? it : b), {});
  const w = multi ? best.width : job.width, h = multi ? best.height : job.height;
  $("resStat").hidden = isAudio || !w;
  $("resStat").querySelector("small").textContent = multi ? "أعلى دقة" : "الأبعاد";
  $("res").textContent = w ? `${w}×${h}` : "";
  $("fpsStat").hidden = isAudio || multi || !job.fps;
  $("fps").textContent = job.fps ? `${Math.round(job.fps)} fps` : "";
  $("codecStat").hidden = isAudio || multi || !job.vcodec;
  $("codec").textContent = job.vcodec || "";

  show(ui.resultCard);
  if (isIOS) {
    if (files) { resetSaveButton(); showShareReady(job, files); }
    else prepareShare(job);
  }
  else {
    resetSaveButton();
    downloadAll(job).then(() => {
      if (current !== job) return;
      markSaved(false);
      ui.saveHint.textContent = multi
        ? "انحفظ الكل في التنزيلات — لو المتصفح سألك «تنزيل ملفات متعددة» اختر سماح. اضغط الزر للرجوع"
        : "انحفظ في التنزيلات/المعرض. اضغط الزر للرجوع للرئيسية";
    });
  }
}

async function downloadAll(job) {
  const n = (job.items || []).length || 1;
  for (let i = 0; i < n; i++) {
    const a = document.createElement("a");
    a.href = fileUrl(job, i);
    a.download = job.items?.[i]?.filename || "";
    document.body.appendChild(a);
    a.click();
    a.remove();
    if (i < n - 1) await new Promise((r) => setTimeout(r, 400));
  }
}

/* آيفون: نجهّز الملفات ثم ضغطة وحدة تفتح "حفظ" لكل الصور/المقاطع */
const MIME = { mp4: "video/mp4", mov: "video/quicktime", m4v: "video/mp4", mp3: "audio/mpeg", m4a: "audio/mp4",
  jpg: "image/jpeg", jpeg: "image/jpeg", png: "image/png", heic: "image/heic", gif: "image/gif", webp: "image/webp" };

async function prepareShare(job) {
  const items = job.items || [];
  resetSaveButton();
  ui.save.disabled = true;
  ui.saveLabel.textContent = "جاري التجهيز…";
  try {
    const files = await Promise.all(items.map(async (it, i) => {
      const r = await fetch(fileUrl(job, i));
      if (!r.ok) throw new Error("file " + r.status);
      const blob = await r.blob();
      const ext = (it.ext || it.filename.split(".").pop() || "").toLowerCase();
      // اسم بسيط بدون إيموجي أو رموز، ونوع صريح حسب الامتداد — الآيفون يتلخبط من الأسماء الغريبة
      return new File([blob], `hammil-${i + 1}.${ext}`, { type: MIME[ext] || blob.type || "application/octet-stream" });
    }));
    if (current !== job) return;
    if (navigator.canShare?.({ files })) showShareReady(job, files);
    else ui.saveLabel.textContent = "حفظ في الملفات";
  } catch {
    ui.saveLabel.textContent = "حفظ في الملفات";
  }
  ui.save.disabled = false;
}

function showShareReady(job, files) {
  const items = job.items || [];
  readyFiles = files;
  const imgs = items.filter((it) => it.kind === "image").length;
  ui.saveLabel.textContent = job.mode === "audio" ? "حفظ الصوت"
    : items.length > 1 ? `حفظ الكل في الصور (${items.length})` : "حفظ في الصور";
  ui.saveHint.textContent = job.mode === "audio" ? ""
    : imgs && imgs === items.length ? `اختر «حفظ ${imgs > 1 ? imgs + " صور" : "الصورة"}» من القائمة`
    : "اختر «حفظ» من القائمة";
  ui.save.disabled = false;
}

/* بعد الحفظ: «تم الحفظ ✓» ثم نرجع للصفحة الرئيسية */
let homeTimer = null;
function resetSaveButton() {
  clearTimeout(homeTimer);
  clearTimeout(saveWait);
  ui.save.classList.remove("saved", "saving");
  ui.save.disabled = false;
  ui.saveHint.textContent = "";
}
function markSaved(goHomeAfter, delay = 3000) {
  ui.save.classList.add("saved");
  ui.saveLabel.textContent = "تم الحفظ ✓";
  if (goHomeAfter) {
    ui.saveHint.textContent = "راجعين للصفحة الرئيسية…";
    clearTimeout(homeTimer);
    homeTimer = setTimeout(goHome, delay);
  }
}
function goHome() {
  clearTimeout(homeTimer);
  stopPlayers();
  current = null;
  readyFiles = null;
  ui.url.value = "";
  syncInput();
  show(null);
}

/* ضغطة الحفظ: الزر يصير رمادي «جاري الحفظ…»، ولما يخلص «تم الحفظ ✓» ثم نرجع للرئيسية.
   الآيفون أحياناً ما يبلّغ الموقع إن الحفظ خلص (خلل في Safari)، فلو ما وصلنا رد خلال
   ٤ ثواني نعتبره انحفظ. ولو سكّرت القائمة بدون حفظ يرجع الزر زي ما كان. */
let saveWait = null;
function markSaving() {
  clearTimeout(homeTimer);
  ui.save.classList.remove("saved");
  ui.save.classList.add("saving");
  ui.save.disabled = true;
  ui.saveLabel.textContent = "جاري الحفظ…";
  ui.saveHint.textContent = "";
}
function finishSaved() {
  clearTimeout(saveWait);
  ui.save.classList.remove("saving");
  ui.save.disabled = false;
  markSaved(true, 3000);
}

ui.save.addEventListener("click", async () => {
  if (!current || ui.save.classList.contains("saving")) return;
  if (ui.save.classList.contains("saved")) return goHome();
  const job = current;
  markSaving();
  if (readyFiles) {
    const files = readyFiles;
    let settled = false;
    clearTimeout(saveWait);
    saveWait = setTimeout(() => { if (!settled && current === job) finishSaved(); }, 4000);
    try {
      await navigator.share({ files });
      settled = true;
      if (current === job) finishSaved();
    } catch (e) {
      settled = true;
      clearTimeout(saveWait);
      ui.save.classList.remove("saving");
      restoreAfterShare(job, files, e.name !== "AbortError");
    }
    return;
  }
  await downloadAll(job);
  if (current === job) setTimeout(finishSaved, 800);
});

function restoreAfterShare(job, files, failed) {
  clearTimeout(homeTimer);
  if (current !== job) done(job, files);   // كنا رجعنا للرئيسية: نرجّع المقطع
  resetSaveButton();
  if (failed) {
    // الآيفون رفض الحفظ في الصور: نعطيه الحفظ في الملفات بدالها
    readyFiles = null;
    ui.saveLabel.textContent = "حفظ في الملفات";
    ui.saveHint.textContent = "ما قدر الآيفون يحفظه في الصور — اضغط مرة ثانية لحفظه في الملفات";
  } else {
    showShareReady(job, files);
  }
}

function fail(msg, detail = "") {
  clearTimeout(pollTimer);
  $("errorText").textContent = msg || "صار خطأ غير متوقع";
  // السبب التقني بخط صغير: لو صوّرت الشاشة نعرف وش صار بالضبط
  $("errorDetail").textContent = detail || "";
  $("errorDetail").hidden = !detail;
  show(ui.errorCard);
}

$("again").addEventListener("click", () => { goHome(); ui.url.focus(); });
$("retry").addEventListener("click", () => lastUrl ? start(lastUrl) : show(null));

/* ---------- المشاركة من التطبيقات (Share Target) أو ?url= ---------- */
(() => {
  const q = new URLSearchParams(location.search);
  const shared = [q.get("url"), q.get("text"), q.get("title")].map(findUrl).find(Boolean);
  if (q.get("mode") === "audio") setMode("audio");
  if (shared) {
    history.replaceState(null, "", "/");
    ui.url.value = shared;
    syncInput();
    start(shared);
  }
})();

$("ver").textContent = `الإصدار ${APP_VERSION}`;

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js", { updateViaCache: "none" })
    .then((r) => r.update()).catch(() => {});
}

/* لو الجوال شايل نسخة قديمة: نمسح المخزن ونعيد التحميل مرة وحدة */
(async () => {
  try {
    const { version } = await (await fetch("/api/version", { cache: "no-store" })).json();
    if (!version || version === APP_VERSION) return sessionStorage.removeItem("hammil-reloaded");
    if (sessionStorage.getItem("hammil-reloaded") === version) return;
    sessionStorage.setItem("hammil-reloaded", version);
    if (window.caches) for (const k of await caches.keys()) await caches.delete(k);
    for (const r of (await navigator.serviceWorker?.getRegistrations?.()) || []) await r.unregister();
    location.reload();
  } catch {}
})();

$("shortcutUrl").textContent = `${location.origin}/api/download?url=`;
