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
let readyFile = null;    // ملف جاهز للمشاركة (آيفون)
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
  ui.goLabel.textContent = has ? "حمّل الآن" : "الصق وحمّل";
}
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
};

async function start(text) {
  const url = findUrl(text);
  if (!url) return;
  lastUrl = url;
  clearTimeout(pollTimer);
  readyFile = null;
  current = null;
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
    if (job.stage === "error") return fail(job.error);
    renderStage(job);
  } catch (err) {
    return fail(err.message || "انقطع الاتصال");
  }
  pollTimer = setTimeout(() => poll(id), 600);
}

function renderStage(job) {
  const [title, sub] = STAGES[job.stage] || STAGES.analyzing;
  ui.stageText.textContent = title;
  let subText = sub;
  if (job.stage === "downloading") {
    const part = job.part === "audio" ? "الصوت" : "الفيديو";
    const speed = job.speed ? ` · ${fmtSize(job.speed)}/ث` : "";
    subText = `${part}${speed}`;
  }
  ui.stageSub.textContent = subText;
  const p = job.stage === "downloading" && job.progress != null ? job.progress : null;
  ui.pct.textContent = p != null ? `${Math.floor(p)}%` : "";
  ui.bar.classList.toggle("indeterminate", p == null);
  ui.barFill.style.width = p != null ? `${p}%` : "";
}

function done(job) {
  current = job;
  $("thumb").src = job.thumbnail || "";
  $("thumbBox").hidden = !job.thumbnail;
  $("dur").hidden = !job.duration;
  $("dur").textContent = fmtDur(job.duration);
  $("platform").textContent = job.platform || "";
  $("title").textContent = job.title || "مقطع";
  $("quality").textContent = job.quality || "—";
  $("size").textContent = fmtSize(job.size);

  const isAudio = job.mode === "audio";
  $("resStat").hidden = isAudio || !job.width;
  $("res").textContent = job.width ? `${job.width}×${job.height}` : "";
  $("fpsStat").hidden = isAudio || !job.fps;
  $("fps").textContent = job.fps ? `${Math.round(job.fps)} fps` : "";
  $("codecStat").hidden = isAudio || !job.vcodec;
  $("codec").textContent = job.vcodec || "";

  show(ui.resultCard);
  if (isIOS) prepareShare(job);
  else {
    ui.saveLabel.textContent = "حفظ مرة ثانية";
    ui.saveHint.textContent = "بدأ الحفظ تلقائياً — تلقاه في التنزيلات/المعرض";
    downloadDirect(job);
  }
}

function downloadDirect(job) {
  const a = document.createElement("a");
  a.href = `/api/file/${job.id}`;
  a.download = job.filename || "";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

/* آيفون: نجهّز الملف ثم ضغطة وحدة تفتح "حفظ الفيديو" */
async function prepareShare(job) {
  ui.save.disabled = true;
  ui.saveLabel.textContent = "جاري التجهيز…";
  ui.saveHint.textContent = "";
  try {
    const r = await fetch(`/api/file/${job.id}`);
    const blob = await r.blob();
    const type = job.ext === "mp3" ? "audio/mpeg" : "video/mp4";
    const file = new File([blob], job.filename || `video.${job.ext || "mp4"}`, { type });
    if (current !== job) return;
    if (navigator.canShare?.({ files: [file] })) {
      readyFile = file;
      ui.saveLabel.textContent = job.mode === "audio" ? "حفظ الصوت" : "حفظ في الصور";
      ui.saveHint.textContent = "اختر «حفظ الفيديو» من القائمة";
    } else {
      ui.saveLabel.textContent = "حفظ في الملفات";
    }
  } catch {
    ui.saveLabel.textContent = "حفظ في الملفات";
  }
  ui.save.disabled = false;
}

ui.save.addEventListener("click", async () => {
  if (!current) return;
  if (readyFile) {
    try { await navigator.share({ files: [readyFile] }); return; }
    catch (e) { if (e.name === "AbortError") return; }
  }
  downloadDirect(current);
});

function fail(msg) {
  clearTimeout(pollTimer);
  $("errorText").textContent = msg || "صار خطأ غير متوقع";
  show(ui.errorCard);
}

$("again").addEventListener("click", () => {
  ui.url.value = ""; syncInput(); show(null); ui.url.focus();
});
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

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}

$("shortcutUrl").textContent = `${location.origin}/api/download?url=`;
