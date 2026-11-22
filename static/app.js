// AI 마피아 웹 화면. 0.8초마다 서버에서 새 기록을 받아와 그립니다.
const $ = (s) => document.querySelector(s);
const PHASE = {
  ready: ["🎭", "게임 준비"], night: ["🌙", "밤"], morning: ["☀️", "아침"],
  day: ["💬", "낮 토론"], vote: ["🗳️", "투표"], defense: ["⚖️", "최후의 반론"], trial: ["⚖️", "찬반 투표"],
  end: ["🏁", "게임 종료"],
};
const PHASE_KO = { night: "밤", discussion: "토론", vote: "투표", defense: "최후의 반론", trial_vote: "찬반 투표" };
const PALETTE = ["#f2a07b", "#7fb8e6", "#9fd8a0", "#f2d36b", "#c6a3e0", "#f08f8f",
                 "#76d4c4", "#f5bf7a", "#b0bec5", "#a5e0b6", "#d7a6e8", "#8fc1e3"];

let gameId = null, lastId = 0, pollToken = 0, actionKey = null, endShown = false;
let myName = null, latest = null, sideKey = null;
let colors = {};

const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function colorOf(name) {
  if (!(name in colors)) colors[name] = PALETTE[Object.keys(colors).length % PALETTE.length];
  return colors[name];
}
const avatar = (name, cls = "") =>
  `<span class="avatar ${cls}" style="--c:${colorOf(name)}">${esc(String(name).slice(0, 1))}</span>`;

async function api(path, opts = {}) {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  let data = {};
  try { data = await r.json(); } catch { /* 빈 응답 */ }
  if (!r.ok) {
    const err = new Error(data.detail || `요청 실패 (${r.status})`);
    err.status = r.status;
    throw err;
  }
  return data;
}

// 브라우저마다 고정된 번호: 같은 사람이 새 게임을 시작하면 서버가 이전 게임을 끝냄
function clientId() {
  try {
    let id = localStorage.getItem("mafia-client");
    if (!id) {
      id = (crypto.randomUUID ? crypto.randomUUID() : String(Math.random()).slice(2));
      localStorage.setItem("mafia-client", id);
    }
    return id;
  } catch { return null; }
}

async function showCapacity() {
  try {
    const c = await api("/api/capacity");
    $("#capacity").textContent = `지금 ${c.running}/${c.max}명 플레이 중`;
  } catch { /* 표시 생략 */ }
}

// ---------- 시작 ----------
async function init() {
  try { $("#nick").value = localStorage.getItem("mafia-nick") || ""; } catch { /* 저장소 없음 */ }
  try {
    const c = await api("/api/config");
    $("#mode").innerHTML = c.backend === "mock"
      ? "⚠️ 테스트 모드(mock): AI가 무작위로 말해요. <code>.env</code>에 API 키를 넣으면 진짜 AI와 플레이해요."
      : `AI 모델: ${esc(c.model)}`;
  } catch { /* 서버 정보 없음 */ }
  showCapacity();
  $("#start-form").addEventListener("submit", startGame);
  $("#btn-quit").addEventListener("click", quitGame);
  $("#btn-pause").addEventListener("click", togglePause);
}

let waitTimer = null;

async function startGame(e) {
  if (e) e.preventDefault();
  clearTimeout(waitTimer);
  const name = $("#nick").value.trim();
  if (!name) return;
  const btn = $("#start-form button");
  btn.disabled = true;
  btn.textContent = "마을 만드는 중…";
  $("#start-error").textContent = "";
  try {
    const { id } = await api("/api/games", { method: "POST", body: JSON.stringify({ name, client: clientId() }) });
    try { localStorage.setItem("mafia-nick", name); } catch { /* 무시 */ }
    gameId = id; lastId = 0; actionKey = null; sideKey = null; endShown = false; colors = {};
    $("#feed").innerHTML = "";
    $("#end").classList.add("hidden");
    $("#start").classList.add("hidden");
    $("#game").classList.remove("hidden");
    startPolling();
  } catch (err) {
    if (err.status === 503) {   // 자리가 꽉 참: 10초마다 자동으로 다시 시도
      $("#start-error").textContent = `⏳ ${err.message}`;
      showCapacity();
      waitTimer = setTimeout(startGame, 10000);
      btn.disabled = false;
      btn.textContent = "대기 중… (누르면 바로 다시 시도)";
      return;
    }
    $("#start-error").textContent = err.message;
  }
  btn.disabled = false;
  btn.textContent = "게임 시작";
}

// 일시 정지 / 계속: 멈추면 AI도 새로 말하지 않고 토론·투표 제한 시간도 멈춰요
async function togglePause() {
  if (!gameId || !latest || latest.status !== "running") return;
  const btn = $("#btn-pause");
  btn.disabled = true;
  try {
    await api(`/api/games/${gameId}/${latest.paused ? "resume" : "pause"}`, { method: "POST" });
    latest.paused = !latest.paused;
    renderPause(latest);
  } catch (err) {
    $("#thinking").textContent = err.message;
  } finally {
    btn.disabled = false;
  }
}

function renderPause(s) {
  const btn = $("#btn-pause");
  btn.textContent = s.paused ? "▶ 계속" : "⏸ 일시 정지";
  btn.classList.toggle("on", !!s.paused);
  btn.style.display = s.status === "running" ? "" : "none";
  document.body.classList.toggle("paused", !!s.paused);
}

function quitGame() {
  if (latest && latest.status === "running" && !confirm("게임을 그만둘까요?")) return;
  if (gameId) api(`/api/games/${gameId}`, { method: "DELETE" }).catch(() => {});
  gameId = null;
  pollToken++;
  document.body.dataset.phase = "ready";
  $("#end").classList.add("hidden");
  $("#game").classList.add("hidden");
  $("#start").classList.remove("hidden");
}

// ---------- 서버 상태 받아오기 ----------
function startPolling() {
  const token = ++pollToken;
  const loop = async () => {
    if (token !== pollToken) return;
    try {
      const s = await api(`/api/games/${gameId}?since=${lastId}`);
      if (token !== pollToken) return;
      render(s);
      if (s.status !== "running") return;
    } catch (err) {
      $("#thinking").textContent = "서버 연결이 끊겼어요. 다시 시도하는 중…";
    }
    setTimeout(loop, 800);
  };
  loop();
}

function render(s) {
  latest = s;
  myName = s.me.name;
  s.players.forEach((p) => colorOf(p.name));
  lastId = s.last_id;

  const feed = $("#feed");
  const nearBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 150;
  if (s.events.length) {
    feed.insertAdjacentHTML("beforeend", s.events.map(renderEvent).join(""));
    if (nearBottom) feed.scrollTop = feed.scrollHeight;
    const reveal = s.events.filter((e) => e.kind === "reveal").pop();
    if (reveal) showReveal(reveal);
  }
  renderHeader(s);
  renderSide(s);
  $("#thinking").innerHTML = s.thinking.length
    ? `${s.thinking.map(esc).join(", ")} 생각 중<span class="dots"></span>` : "";
  renderAction(s);
  if (s.status === "finished" && s.result && !endShown) {
    endShown = true;
    setTimeout(() => showEnd(s.result), 900);
  }
}

function renderEvent(ev) {
  const t = esc(ev.text);
  switch (ev.kind) {
    case "phase":
      return `<div class="ev-phase">${t}</div>`;
    case "speech": {
      const mine = ev.actor === myName;
      return `<div class="msg ${mine ? "mine" : ""}">${mine ? "" : avatar(ev.actor)}
        <div class="bubble-wrap"><div class="who">${esc(ev.actor)}</div><div class="bubble">${t}</div></div></div>`;
    }
    case "mafia": {
      const mine = ev.actor === myName;
      return `<div class="msg mafia ${mine ? "mine" : ""}">${mine ? "" : avatar(ev.actor)}
        <div class="bubble-wrap"><div class="who">🔪 ${esc(ev.actor)} · 마피아끼리만 보여요</div>
        <div class="bubble">${t}${ev.target && !mine ? ` <span class="pick">→ ${esc(ev.target)}</span>` : ""}</div></div></div>`;
    }
    case "vote":
      return `<div class="ev-vote">${avatar(ev.actor, "sm")}<b>${esc(ev.actor)}</b> → ${ev.target ? `<b>${esc(ev.target)}</b>` : "기권"}
        ${ev.text ? `<span class="reason">“${t}”</span>` : ""}</div>`;
    case "private":
      return `<div class="ev-private">🔒 ${t}</div>`;
    case "death":
      return `<div class="ev-death">💀 ${t}</div>`;
    case "reveal":
      return `<div class="ev-reveal ${ev.bad ? "bad" : "good"}">${ev.bad ? "🔪" : "🕊️"} ${t}</div>`;
    case "news":
      return `<div class="ev-news">📢 ${t}</div>`;
    case "end":
      return `<div class="ev-end">🏁 ${t}</div>`;
    default:
      return `<div class="ev-system">${t}</div>`;
  }
}

// 처형 결과 연출: 화면 가운데에 크게 띄웠다가 사라짐 (마피아 팀이면 붉게, 아니면 푸르게)
function showReveal(ev) {
  const old = document.querySelector(".reveal-overlay");
  if (old) old.remove();
  const el = document.createElement("div");
  el.className = `reveal-overlay ${ev.bad ? "bad" : "good"}`;
  el.innerHTML = `<div class="reveal-card">${avatar(ev.actor)}
    <div class="reveal-name">${esc(ev.actor)}</div>
    <div class="reveal-verdict">${ev.bad ? "🔪 마피아 팀이었습니다!" : "🕊️ 마피아 팀이 아니었습니다"}</div></div>`;
  el.onclick = () => el.remove();
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 3200);
}

function renderHeader(s) {
  const [icon, label] = PHASE[s.phase] || PHASE.ready;
  $("#phase").textContent = s.day && s.phase !== "end" ? `${icon} ${s.day}일차 ${label}` : `${icon} ${label}`;
  document.body.dataset.phase = s.phase;
  const alive = s.players.filter((p) => p.alive).length;
  let text = `생존 ${alive} / ${s.players.length}`;
  const c = s.chat || {};
  const clock = (t) => `${Math.floor(t / 60)}:${String(t % 60).padStart(2, "0")}`;
  if (c.open) text += ` · 토론 ${clock(c.seconds_left)} · AI 발언 ${c.turns_left}번 남음`;
  if (s.pending && s.pending.timed) text += ` · 남은 시간 ${clock(s.pending.seconds_left)}`;
  if (s.paused) text += " · ⏸ 일시 정지 중";
  $("#status-text").textContent = text;
  renderPause(s);
}

function renderSide(s) {
  const key = JSON.stringify([s.me, s.players]);
  if (key === sideKey) return;
  sideKey = key;
  $("#role-card").innerHTML = `<div class="role-label">${esc(s.me.name)}님의 직업</div>
    <div class="role-name role-${esc(s.me.role)}">${esc(s.me.role)}</div><p>${esc(s.me.desc)}</p>
    ${s.me.alive ? "" : '<div class="dead-badge">💀 사망 · 관전 중</div>'}`;
  $("#players").innerHTML = s.players.map((p) => {
    const bad = p.tag && /마피아|스파이/.test(p.tag) && !p.tag.includes("아님");
    return `<li class="${p.alive ? "" : "dead"} ${p.me ? "me" : ""}">${avatar(p.name, "sm")}
      <span class="pname">${esc(p.name)}</span>${p.tag ? `<span class="ptag ${bad ? "bad" : ""}">${esc(p.tag)}</span>` : ""}</li>`;
  }).join("");
  $("#notes").innerHTML = s.me.notes.length
    ? s.me.notes.map((n) => `<li>${esc(n)}</li>`).join("") : '<li class="empty">아직 없어요</li>';
}

// ---------- 내 행동 입력 ----------
function renderAction(s) {
  const box = $("#action");
  const p = s.pending;
  const chatOpen = s.chat && s.chat.open && s.me.alive;
  const key = s.status !== "running" ? `over:${s.status}` : p ? `p:${p.id}`
    : chatOpen ? `chat:${s.day}` : s.me.alive ? "wait" : "dead";
  if (key === actionKey) return;
  actionKey = key;

  if (s.status === "finished") {
    box.innerHTML = `<div class="row" style="justify-content:center">
      <button id="btn-result">결과 보기</button><button id="btn-new" class="ghost">새 게임</button></div>`;
    $("#btn-result").onclick = () => showEnd(s.result);
    $("#btn-new").onclick = quitGame;
    return;
  }
  if (s.status !== "running") {
    const msg = s.status === "error" ? `오류로 게임이 멈췄어요: ${esc(s.error)}` : "응답이 없어 게임이 종료되었어요.";
    box.innerHTML = `<div class="wait error">${msg}</div><div class="row"><button id="btn-new">새 게임</button></div>`;
    $("#btn-new").onclick = quitGame;
    return;
  }
  if (!p && chatOpen) {
    renderChat(box);
    return;
  }
  if (!p) {
    box.innerHTML = `<div class="wait">${s.me.alive ? "다른 사람들의 차례예요…" : "💀 관전 중이에요. 게임이 끝날 때까지 지켜보세요."}</div>`;
    return;
  }
  if (p.kind === "speech") {
    box.innerHTML = `<div class="prompt">${esc(p.prompt)}</div>
      <form id="speech-form" class="speech">
        <textarea id="speech" rows="2" maxlength="300" placeholder="예: 민수 님, 아까 왜 지은 님을 감쌌어요?"></textarea>
        <div class="row">${p.allow_skip ? '<button type="button" id="skip" class="ghost">넘기기</button>' : ""}
          <button type="submit">말하기</button></div>
      </form><div class="action-error"></div>`;
    const ta = $("#speech");
    ta.focus();
    ta.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        $("#speech-form").requestSubmit();
      }
    });
    $("#speech-form").addEventListener("submit", (e) => {
      e.preventDefault();
      const v = ta.value.trim();
      if (v) send(p.id, v);
    });
    const skip = $("#skip");
    if (skip) skip.onclick = () => send(p.id, null);
  } else {
    const tags = Object.fromEntries(s.players.map((x) => [x.name, x.tag]));
    const isPlayer = (o) => s.players.some((x) => x.name === o);   // 찬성/반대·아끼기 같은 선택지엔 얼굴 아이콘 없음
    box.innerHTML = `<div class="prompt">${esc(p.prompt)}</div><div class="targets">${p.options.map((o) =>
      `<button class="target" data-v="${esc(o)}">${isPlayer(o) ? avatar(o, "sm") : ""}${esc(o)}${tags[o] ? ` <small>(${esc(tags[o])})</small>` : ""}</button>`
    ).join("")}</div><div class="action-error"></div>`;
    box.querySelectorAll(".target").forEach((b) => (b.onclick = () => send(p.id, b.dataset.v)));
  }
}

// 자유 토론: 아무 때나 말하기 + 투표로 넘어가기
function renderChat(box) {
  box.innerHTML = `<div class="prompt">💬 자유 토론 중이에요. 아무 때나 말하세요. AI 이름을 부르면 그 AI가 대답해요.</div>
    <form id="chat-form" class="speech">
      <textarea id="speech" rows="2" maxlength="300" placeholder="예: 준호 님, 경찰이면 어젯밤 누구를 조사했어요?"></textarea>
      <div class="row"><button type="button" id="vote-now" class="ghost">투표로 넘어가기</button>
        <button type="submit" id="chat-send">말하기</button></div>
    </form><div class="action-error"></div>`;
  const ta = $("#speech"), err = box.querySelector(".action-error");
  ta.focus();
  ta.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      $("#chat-form").requestSubmit();
    }
  });
  $("#chat-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = ta.value.trim();
    if (!text) return;
    const btn = $("#chat-send");
    btn.disabled = true;
    try {
      await api(`/api/games/${gameId}/chat`, { method: "POST", body: JSON.stringify({ text }) });
      ta.value = "";
      err.textContent = "";
    } catch (ex) {
      err.textContent = ex.message;
    } finally {
      btn.disabled = false;
      ta.focus();
    }
  });
  $("#vote-now").onclick = async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = "투표 요청함…";
    try {
      await api(`/api/games/${gameId}/vote-now`, { method: "POST" });
    } catch (ex) {
      err.textContent = ex.message;
      btn.disabled = false;
      btn.textContent = "투표로 넘어가기";
    }
  };
}

async function send(reqId, value) {
  const box = $("#action");
  box.querySelectorAll("button, textarea").forEach((el) => (el.disabled = true));
  try {
    await api(`/api/games/${gameId}/action`, { method: "POST", body: JSON.stringify({ request_id: reqId, value }) });
    actionKey = `sent:${reqId}`;
    box.innerHTML = '<div class="wait">전달했어요…</div>';
  } catch (err) {
    box.querySelectorAll("button, textarea").forEach((el) => (el.disabled = false));
    const errBox = box.querySelector(".action-error");
    if (errBox) errBox.textContent = err.message;
  }
}

// ---------- 엔딩 ----------
const isEvil = (a) => ["마피아", "스파이"].includes(a.role);

function suspicionLine(a) {
  const sus = a.suspicion_of_me;
  if (!sus.length) return "나에 대한 투표 기록이 없어요.";
  const hit = sus.find((x) => x.score >= 60);
  const max = Math.max(...sus.map((x) => x.score));
  if (isEvil(a)) {   // 마피아 팀은 정체를 알기 때문에 '의심'이 아니라 '없애야 할 위협'으로 점수를 매김
    return hit ? `마피아 팀이라 나를 의심한 게 아니라, ${hit.day}일차부터 <b>${hit.score}%</b> 위협으로 봤어요.`
               : `마피아 팀이라 나를 크게 위협으로 보지 않았어요. (최고 ${max}%)`;
  }
  return hit ? `${hit.day}일차부터 나를 <b>${hit.score}%</b> 의심했어요.`
             : `끝까지 나를 크게 의심하지 않았어요. (최고 ${max}%)`;
}

function showEnd(r) {
  const withSus = r.ai.filter((a) => a.suspicion_of_me.length && !isEvil(a));   // '나를 의심한 AI'는 시민 팀만
  const last = (a) => a.suspicion_of_me[a.suspicion_of_me.length - 1].score;
  const top = withSus.sort((a, b) => last(b) - last(a))[0];
  const headline = top
    ? `나를 가장 의심한 AI는 <b>${esc(top.name)}</b>(${esc(top.role)}) · 마지막 의심도 ${last(top)}%`
    : "AI들의 의심도 기록이 없어요.";

  const reveal = r.players.map((p) => `<div class="${p.alive ? "" : "dead"}">${avatar(p.name, "sm")}
    <span>${esc(p.name)}${p.human ? " (나)" : ""}</span> <span class="role-tag role-${esc(p.role)}">${
      p.orig_role && p.orig_role !== p.role ? `${esc(p.orig_role)}→` : ""}${esc(p.role)}</span></div>`).join("");

  const evil = (a) => (["마피아", "스파이"].includes(a.role) ? -1 : 0);
  const cards = r.ai.slice().sort((a, b) => evil(a) - evil(b)).map((a) => {
    const thoughts = a.thoughts.filter((t) => t.thought).map((t) =>
      `<li><span class="tday">${t.day}일차 ${PHASE_KO[t.phase] || ""}${t.target ? ` → ${esc(t.target)}` : ""}</span>${esc(t.thought)}</li>`
    ).join("");
    return `<div class="ai-card">
      <div class="ai-head">${avatar(a.name)}<div><b>${esc(a.name)}</b>
        <span class="role-tag role-${esc(a.role)}">${esc(a.role)}</span>${a.alive ? "" : ' <span class="dead-tag">사망</span>'}
        <div class="persona">${esc(a.personality)}</div></div></div>
      <div class="sus">${suspicionLine(a)}</div>
      ${a.suspicion_of_me.length ? `<div class="sus-days">${a.suspicion_of_me.map((x) => `${x.day}일차 ${x.score}%`).join(" → ")}</div>` : ""}
      <details><summary>속마음 기록 보기</summary><ul class="thoughts">${thoughts || "<li>기록 없음</li>"}</ul></details>
    </div>`;
  }).join("");

  $("#end-card").innerHTML = `
    <div class="verdict ${r.won ? "win" : "lose"}"><b>${r.won ? "승리!" : "패배…"}</b>
      ${esc(r.winner)} 팀 승리 · ${r.days}일차 · 나는 ${esc(r.me.role)}${r.me.alive ? "" : " (사망)"}</div>
    <div class="title-badge">${esc(r.title)}</div>
    <p class="title-desc">${esc(r.title_desc)}</p>
    <div class="headline">${headline}</div>
    <h3>모두의 정체</h3><div class="reveal">${reveal}</div>
    <h3>AI 속마음 공개</h3>${cards}
    <div class="end-actions">
      <button id="btn-copy">결과 복사</button>
      <button id="btn-log" class="ghost">대화 기록 보기</button>
      <button id="btn-again" class="ghost">새 게임</button>
    </div>
    <div class="stats">LLM ${esc(r.model)} · 호출 ${r.llm_calls}회 · 토큰 ${Number(r.tokens).toLocaleString()} · 형식 오류 ${r.fallbacks}회</div>`;
  $("#end").classList.remove("hidden");
  $("#end").scrollTop = 0;

  $("#btn-copy").onclick = async (e) => {
    const text = `🎭 AI 마피아\n[${r.title}] ${r.me.role}(으)로 ${r.won ? "승리" : "패배"} (${r.days}일차)\n`
      + (top ? `나를 가장 의심한 AI: ${top.name}(${top.role}) ${last(top)}%\n` : "")
      + r.players.map((p) => `${p.name}${p.human ? "(나)" : ""}: ${p.role}`).join(", ");
    try { await navigator.clipboard.writeText(text); e.target.textContent = "복사했어요!"; }
    catch { e.target.textContent = "복사 실패"; }
  };
  $("#btn-log").onclick = () => $("#end").classList.add("hidden");
  $("#btn-again").onclick = quitGame;
}

init();
