"""웹 서버 (FastAPI). 실행: python server.py → 브라우저에서 http://127.0.0.1:8000

설정은 같은 폴더의 .env 파일에서 읽습니다 (.env.example 참고).
"""
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

BASE = Path(__file__).parent


def load_env(path=BASE / ".env"):
    """KEY=VALUE 형식의 .env 파일을 환경변수로 읽습니다 (이미 있는 값은 덮어쓰지 않음)."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            v = re.split(r"\s+#", v, maxsplit=1)[0]   # 줄 끝 주석 제거
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.responses import FileResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from engine import Game  # noqa: E402
from llm import DEFAULT_MODELS, LLMClient  # noqa: E402

BACKEND = (os.getenv("LLM_BACKEND") or ("groq" if os.getenv("GROQ_API_KEY") else "mock")).lower()
MODEL = os.getenv("LLM_MODEL") or None
TURNS = int(os.getenv("DISCUSSION_TURNS", "2"))         # AI 한 명당 하루 평균 발언 수
SECONDS = int(os.getenv("DISCUSSION_SECONDS", "180"))   # 하루 토론 제한 시간(초)
VOTE_SECONDS = int(os.getenv("VOTE_SECONDS", "60"))     # 투표 제한 시간(초)
MEMORY = int(os.getenv("DISCUSSION_MEMORY", "16"))
REASONING = os.getenv("REASONING", "low")
REASONING = None if REASONING.lower() in ("", "none") else REASONING
MOCK_DELAY = float(os.getenv("MOCK_DELAY", "1.0"))
# AI 발언 사이 사람이 읽을 시간 (글자당 초). 100자면 약 1.5 + 7 = 8.5초. 0이면 기다리지 않음
SPEECH_PACE = float(os.getenv("SPEECH_PACE", "0.07"))
GAME_TTL = 3 * 60 * 60   # 3시간 지난 게임은 정리
# 여러 사람이 동시에 접속할 때: 동시에 진행할 수 있는 게임 수 (AI 모델 하나를 다 같이 쓰므로 제한)
MAX_GAMES = int(os.getenv("MAX_GAMES", "3"))
IDLE_SECONDS = int(os.getenv("IDLE_SECONDS", "120"))   # 화면이 이만큼 상태를 안 받아 가면(창 닫음) 게임 종료

app = FastAPI(title="AI 마피아")
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
GAMES: dict = {}
GAMES_LOCK = threading.Lock()


@app.middleware("http")
async def no_cache(request, call_next):
    """화면 파일을 고치면 브라우저가 옛 파일을 쓰지 않도록 매번 새로 확인하게 합니다."""
    resp = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


class NewGame(BaseModel):
    name: str
    client: Optional[str] = None   # 브라우저마다 정해지는 번호. 같은 사람이 새 게임을 시작하면 이전 게임을 끝냄


class Action(BaseModel):
    request_id: int
    value: Optional[str] = None


def cleanup():
    """오래된 게임은 지우고, 창을 닫아 상태를 안 받아 가는 게임은 멈춰서 자리를 돌려받습니다."""
    now = time.time()
    with GAMES_LOCK:
        for gid in [g for g, game in GAMES.items() if now - game.created > GAME_TTL]:
            GAMES.pop(gid).stop()
        for gid, game in list(GAMES.items()):
            if game.status == "running" and now - getattr(game, "last_seen", now) > IDLE_SECONDS:
                GAMES.pop(gid).stop()


def running_games():
    return [g for g in GAMES.values() if g.status == "running"]


def cleanup_loop():
    while True:
        time.sleep(15)
        try:
            cleanup()
        except Exception:
            pass


threading.Thread(target=cleanup_loop, daemon=True).start()


def get_game(gid) -> Game:
    game = GAMES.get(gid)
    if not game:
        raise HTTPException(404, "게임을 찾을 수 없어요. 새 게임을 시작해 주세요.")
    return game


@app.get("/")
def index():
    return FileResponse(BASE / "static" / "index.html")


@app.get("/api/config")
def config():
    return {"backend": BACKEND, "model": MODEL or DEFAULT_MODELS.get(BACKEND)}


@app.post("/api/games")
def create_game(body: NewGame):
    name = re.sub(r"[\[\]:\r\n]", "", body.name).strip()[:10]
    if not name:
        raise HTTPException(400, "닉네임을 입력해 주세요.")
    cleanup()
    with GAMES_LOCK:
        if body.client:   # 같은 브라우저의 이전 게임은 끝냄 (한 사람당 한 게임)
            for gid, g in list(GAMES.items()):
                if getattr(g, "client", None) == body.client and g.status == "running":
                    GAMES.pop(gid).stop()
        busy = len(running_games())
        if busy >= MAX_GAMES:
            raise HTTPException(503, f"지금 {busy}명이 플레이 중이라 자리가 없어요. 자리가 나면 자동으로 시작할게요.")
        try:
            llm = LLMClient(BACKEND, MODEL, reasoning_effort=REASONING, mock_delay=MOCK_DELAY)
        except Exception as e:
            raise HTTPException(500, str(e))
        game = Game(llm, name, discussion_turns=TURNS, discussion_seconds=SECONDS, vote_seconds=VOTE_SECONDS,
                    discussion_memory=MEMORY, pace=SPEECH_PACE)
        game.client, game.last_seen = body.client, time.time()
        gid = uuid.uuid4().hex[:12]
        GAMES[gid] = game
    game.start()
    return {"id": gid}


@app.get("/api/capacity")
def capacity():
    """시작 화면에 '지금 몇 명 플레이 중'을 보여 주기 위한 정보."""
    with GAMES_LOCK:
        return {"running": len(running_games()), "max": MAX_GAMES}


@app.get("/api/games/{gid}")
def game_state(gid: str, since: int = 0):
    game = get_game(gid)
    game.last_seen = time.time()   # 화면이 살아 있다는 신호 (끊기면 cleanup이 게임을 멈춤)
    return game.state(max(0, since))


@app.post("/api/games/{gid}/action")
def game_action(gid: str, body: Action):
    ok, msg = get_game(gid).submit(body.request_id, body.value)
    if not ok:
        raise HTTPException(409, msg)
    return {"ok": True}


class Chat(BaseModel):
    text: str


@app.post("/api/games/{gid}/chat")
def game_chat(gid: str, body: Chat):
    ok, msg = get_game(gid).human_chat(body.text)
    if not ok:
        raise HTTPException(409, msg)
    return {"ok": True}


@app.post("/api/games/{gid}/vote-now")
def game_vote_now(gid: str):
    ok, msg = get_game(gid).request_vote()
    if not ok:
        raise HTTPException(409, msg)
    return {"ok": True}


@app.post("/api/games/{gid}/pause")
def game_pause(gid: str):
    ok, msg = get_game(gid).pause()
    if not ok:
        raise HTTPException(409, msg)
    return {"ok": True}


@app.post("/api/games/{gid}/resume")
def game_resume(gid: str):
    ok, msg = get_game(gid).resume()
    if not ok:
        raise HTTPException(409, msg)
    return {"ok": True}


@app.delete("/api/games/{gid}")
def game_quit(gid: str):
    with GAMES_LOCK:
        game = GAMES.pop(gid, None)
    if game:
        game.stop()
    return {"ok": True}


if __name__ == "__main__":
    import uvicorn
    host, port = os.getenv("HOST", "127.0.0.1"), int(os.getenv("PORT", "8000"))
    print(f"\n🎭 AI 마피아 서버 시작: http://{'127.0.0.1' if host == '0.0.0.0' else host}:{port}")
    print(f"   LLM: {BACKEND} / {MODEL or DEFAULT_MODELS.get(BACKEND)}"
          + ("  (테스트 모드: .env에 GROQ_API_KEY를 넣으면 진짜 AI로 바뀜)" if BACKEND == "mock" else ""))
    if BACKEND != "mock":
        print("   모델 순서: " + " → ".join(LLMClient(BACKEND, MODEL, verbose=False).chain))
    uvicorn.run(app, host=host, port=port, log_level="warning")
