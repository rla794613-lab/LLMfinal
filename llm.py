"""LLM 연결 (mafia_llm.ipynb 1번 셀을 웹 서버용으로 옮긴 것).

달라진 점
- 여러 AI가 동시에 호출할 수 있도록 호출 수/토큰 집계에 잠금(lock)을 걸었습니다.
- 호출 하나가 오래 멈추지 않도록 시간 제한을 두었습니다.
- 하루 한도(TPD/RPD)에 걸리면 기다리지 않고 예비 모델로 자동 전환합니다. (Groq는 모델마다 한도가 따로 있음)
- 분당 한도(TPM, 무료는 모델당 8천 토큰)에 걸리면 그 모델은 잠깐 쉬게 하고, 그동안 호출은 한도가 남은
  예비 모델로 넘깁니다. AI 9명이 동시에 투표해도 오래 기다리지 않습니다.
- 여러 회사의 API를 함께 쓸 수 있습니다. .env에 CEREBRAS_API_KEY, GEMINI_API_KEY, OPENROUTER_API_KEY 중
  있는 키는 자동으로 예비 순서에 들어가서, 한 곳의 한도가 차면 다른 곳으로 넘어갑니다.
- mock 백엔드가 진짜처럼 보이도록 약간 기다렸다가 답하고, 투표 때는 의심도 점수도 만들어 줍니다.

모델 이름은 "회사:모델" 형식입니다. 예) groq:openai/gpt-oss-120b, cerebras:gpt-oss-120b, gemini:gemini-3.5-flash
"""
import json
import os
import random
import threading
import time

DEFAULT_MODELS = {
    "mock": "mock",
    "groq": "openai/gpt-oss-120b",   # console.groq.com 의 Models / Limits 페이지에서 다른 모델로 바꿀 수 있음
    "cerebras": "gpt-oss-120b",      # Groq와 같은 모델이라 넘어가도 품질이 비슷함
    "gemini": "gemini-3.5-flash",    # 2.5-flash는 목록에는 있지만 새 키로는 404
    "openrouter": "openai/gpt-oss-120b:free",
    "openai": "gpt-4o-mini",
    "anthropic": "claude-haiku-5-5",
    "ollama": "qwen2.5:7b",
}

# 키가 있으면 주 모델 다음에 자동으로 붙는 다른 회사 (무료 등급이 있는 곳만, 이 순서대로)
EXTRA_PROVIDERS = ["cerebras", "gemini", "openrouter"]

# 같은 회사 안의 예비 모델 (맨 뒤에 붙음. .env의 LLM_FALLBACK_MODELS로 전체 순서를 직접 정할 수도 있음)
FALLBACK_MODELS = {
    "groq": ["openai/gpt-oss-20b", "qwen/qwen3.8-27b"],
}

# OpenAI 호환 API를 쓰는 백엔드: (주소, API 키 환경변수)
OPENAI_COMPATIBLE = {
    "openai": (None, "OPENAI_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "cerebras": ("https://api.cerebras.ai/v1", "CEREBRAS_API_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/", "GEMINI_API_KEY"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "ollama": (os.getenv("OLLAMA_URL", "http://localhost:11434/v1"), None),
}
KEY_ENV = {name: key for name, (_, key) in OPENAI_COMPATIBLE.items()}
KEY_ENV["anthropic"] = "ANTHROPIC_API_KEY"


def has_key(provider):
    env = KEY_ENV.get(provider)
    return env is None or bool(os.getenv(env))


def split_label(label):
    """'gemini:gemini-2.5-flash' → ('gemini', 'gemini-2.5-flash')"""
    provider, _, model = label.partition(":")
    return provider, model

REQUEST_TIMEOUT = 60    # 호출 하나의 최대 대기 시간(초)
MAX_RATE_WAIT = 90      # 분당 한도에 걸렸을 때 이보다 오래 기다려야 하면 하루 한도로 보고 모델 전환
CALL_DEADLINE = 150     # 재시도를 포함해 호출 하나에 쓰는 최대 시간(초)
FAIL_STREAK_LIMIT = 6   # 이만큼 연속으로 실패하면 한도가 찬 것으로 보고 게임을 멈춤

# 로컬 모델 우선 + 넘치면 API: 로컬 모델(Ollama)은 그래픽카드 하나를 모든 게임이 같이 씀.
# 동시에 LOCAL_SLOTS개까지만 보내고, 자리가 OVERFLOW_WAIT초 안에 안 나면 그 호출만 체인의 API 모델로 보냄
LOCAL_PROVIDERS = {"ollama"}
LOCAL_SLOTS = int(os.getenv("LOCAL_SLOTS", "4"))
OVERFLOW_WAIT = float(os.getenv("OVERFLOW_WAIT", "8"))
_slots, _slots_lock = {}, threading.Lock()


def _local_slot(label):
    """모든 게임(모든 LLMClient)이 같이 쓰는 로컬 모델 자리."""
    with _slots_lock:
        return _slots.setdefault(label, threading.Semaphore(LOCAL_SLOTS))

MOCK_SPEECHES = [
    "아직 확실한 건 없지만, 조용한 사람이 좀 수상해 보여요.",
    "저는 시민입니다. 다들 근거를 갖고 얘기해 주세요.",
    "방금 발언이 좀 앞뒤가 안 맞는 것 같은데요?",
    "섣불리 몰아가지 말고 투표 패턴을 봅시다.",
    "어젯밤에 누가 죽었는지 보면 마피아가 누굴 무서워하는지 보이지 않나요?",
    "저를 의심하시는 건 좋은데, 근거부터 말씀해 주세요.",
]


class LLMQuotaError(RuntimeError):
    """모든 모델의 하루 한도를 다 써서 더 진행할 수 없음 (게임을 멈춰야 함)."""


class LLMClient:
    def __init__(self, backend=None, model=None, max_retries=8, verbose=True,
                 reasoning_effort="low", mock_delay=0.0):
        self.backend = (backend or os.getenv("LLM_BACKEND", "mock")).lower()
        if self.backend not in DEFAULT_MODELS:
            raise ValueError(f"알 수 없는 백엔드: {self.backend}")
        primary = model or os.getenv("LLM_MODEL") or DEFAULT_MODELS[self.backend]
        self.chain = self._build_chain(self._label(primary))   # 앞에 있을수록 우선
        self.model = self.chain[0]   # 지금의 주 모델 ("회사:모델")
        self.exhausted = set()   # 하루 한도를 다 쓴 모델
        self.cool = {}           # 분당 한도로 쉬는 모델: {모델: 다시 써도 되는 시각}
        self.no_json = set()     # JSON 모드를 지원 안 하는 모델
        self.no_reasoning = set()
        self.overflow_calls = 0  # 분당 한도 때문에 예비 모델로 넘긴 호출 수
        self.fail_streak = 0     # 연속으로 실패한 호출 수 (성공하면 0)
        self.local_overflow = 0  # 로컬 모델이 꽉 차서 API로 보낸 호출 수
        self.max_retries = max_retries
        self.verbose = verbose
        self.mock_delay = mock_delay
        self.calls = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self.notices = []   # 모델 전환 같은 안내 (게임 화면에 띄움)
        self._lock = threading.Lock()
        self.reasoning_effort = reasoning_effort
        self._clients = {}

        if self.backend != "mock" and not has_key(self.backend):
            raise RuntimeError(f"{KEY_ENV[self.backend]}가 없습니다. mafia_web/.env 파일에 API 키를 넣어 주세요.")

    def _label(self, name):
        """'openai/gpt-oss-20b' → 'groq:openai/gpt-oss-20b' (회사 이름이 없으면 주 백엔드로 봄)"""
        provider, _, rest = name.partition(":")
        return name if provider in DEFAULT_MODELS and rest else f"{self.backend}:{name}"

    def _build_chain(self, primary):
        if self.backend == "mock":
            return [primary]
        env = os.getenv("LLM_FALLBACK_MODELS")
        if env is not None:
            rest = [self._label(m.strip()) for m in env.split(",") if m.strip()]
        else:
            rest = [f"{p}:{DEFAULT_MODELS[p]}" for p in EXTRA_PROVIDERS if p != self.backend]
            rest += [f"{self.backend}:{m}" for m in FALLBACK_MODELS.get(self.backend, [])]
        chain = [primary]
        for label in rest:
            if label not in chain and has_key(split_label(label)[0]):
                chain.append(label)
        return chain

    def _client_for(self, provider):
        with self._lock:
            if provider not in self._clients:
                if provider == "anthropic":
                    import anthropic
                    self._clients[provider] = anthropic.Anthropic(timeout=REQUEST_TIMEOUT, max_retries=0)
                else:
                    from openai import OpenAI
                    base_url, key_env = OPENAI_COMPATIBLE[provider]
                    api_key = os.getenv(key_env) if key_env else "ollama"
                    self._clients[provider] = OpenAI(base_url=base_url, api_key=api_key,
                                                     timeout=REQUEST_TIMEOUT, max_retries=0)
            return self._clients[provider]

    def _count(self, calls=0, tin=0, tout=0):
        with self._lock:
            self.calls += calls
            self.tokens_in += tin
            self.tokens_out += tout

    def take_notices(self):
        with self._lock:
            out, self.notices = self.notices, []
        return out

    # ---------- 공개 메서드 ----------
    def chat(self, system: str, user: str, options=None) -> str:
        """시스템 프롬프트 + 사용자 프롬프트를 보내고 텍스트 응답을 돌려줍니다.
        options는 mock 백엔드가 유효한 선택지를 고를 때만 사용합니다."""
        self._count(calls=1)
        if self.backend == "mock":
            if self.mock_delay:
                time.sleep(random.uniform(0.5, 1.5) * self.mock_delay)
            data = {
                "thought": "(mock) 아직 판단 근거가 부족하니 일단 골라 본다.",
                "speech": random.choice(MOCK_SPEECHES),
                "target": random.choice(options) if options else None,
            }
            if options and "suspicion" in user:
                data["suspicion"] = {o: random.randint(0, 100) for o in options}
            return json.dumps(data, ensure_ascii=False)
        return self._with_retry(system, user)

    # ---------- 내부 ----------
    def _call(self, label, system, user):
        provider, model = split_label(label)
        client = self._client_for(provider)
        if provider == "anthropic":
            resp = client.messages.create(
                model=model, max_tokens=800, system=system,
                messages=[{"role": "user", "content": user}],
            )
            self._count(tin=resp.usage.input_tokens, tout=resp.usage.output_tokens)
            return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")

        kwargs = dict(model=model, messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ])
        if label not in self.no_json:
            kwargs["response_format"] = {"type": "json_object"}
        if self.reasoning_effort and label not in self.no_reasoning:
            kwargs["reasoning_effort"] = self.reasoning_effort
        resp = client.chat.completions.create(**kwargs)
        if resp.usage:
            self._count(tin=resp.usage.prompt_tokens or 0, tout=resp.usage.completion_tokens or 0)
        return resp.choices[0].message.content or ""

    def _retire(self, model, reason):
        """하루 한도 초과/사용 불가 모델을 빼고, 주 모델이 바뀌면 안내를 남깁니다."""
        with self._lock:
            if model in self.exhausted:
                return
            self.exhausted.add(model)
            left = [m for m in self.chain if m not in self.exhausted]
            if model != self.model or not left:
                return
            self.model = left[0]
            msg = f"{model} {reason} → {self.model}(으)로 바꿔서 계속합니다."
            self.notices.append(msg)
        if self.verbose:
            print(f"  🔁 {msg}")

    def _remote_backup(self):
        """로컬이 꽉 찼을 때 대신 쓸 API 모델 (체인에서 로컬이 아니고, 한도가 안 찼고, 쉬는 중이 아닌 첫 모델)."""
        now = time.time()
        with self._lock:
            for m in self.chain:
                if (split_label(m)[0] not in LOCAL_PROVIDERS and m not in self.exhausted
                        and self.cool.get(m, 0) <= now):
                    return m
        return None

    def _pick(self):
        """지금 호출할 모델과 그 전에 기다릴 시간(초). 주 모델이 분당 한도로 쉬는 중이면 예비 모델로 넘깁니다."""
        with self._lock:
            left = [m for m in self.chain if m not in self.exhausted]
            if not left:
                raise LLMQuotaError("오늘 쓸 수 있는 무료 한도를 모두 썼어요. 한도가 풀린 뒤 다시 시도하거나 "
                                    ".env에서 다른 모델(LLM_MODEL)을 지정하세요.")
            now = time.time()
            for m in left:
                if self.cool.get(m, 0) <= now:
                    if m != left[0]:
                        self.overflow_calls += 1
                    return m, 0
            m = min(left, key=lambda x: self.cool.get(x, 0))
            return m, self.cool[m] - now

    def _with_retry(self, system, user):
        """한도 초과(429)나 일시적 오류가 나면 다른 모델로 넘기거나 기다렸다가 다시 시도합니다."""
        wait, start = 5, time.time()
        for attempt in range(self.max_retries * 2):
            if time.time() - start > CALL_DEADLINE:
                break
            model, delay = self._pick()
            if delay > 0:
                time.sleep(delay)
            slot = None
            if split_label(model)[0] in LOCAL_PROVIDERS:
                slot = _local_slot(model)
                backup = self._remote_backup()
                if not slot.acquire(timeout=OVERFLOW_WAIT if backup else None):
                    slot, model = None, backup   # 로컬이 꽉 참 → 이번 호출만 API로
                    with self._lock:
                        self.local_overflow += 1
            try:
                out = self._call(model, system, user)
                self.fail_streak = 0
                return out
            except Exception as e:
                status = getattr(e, "status_code", None)
                name = type(e).__name__
                msg = str(e).lower()

                if status == 429 or name == "RateLimitError":
                    retry_after = _retry_after_seconds(e) or wait
                    daily = "per day" in msg or "(tpd)" in msg or "(rpd)" in msg
                    if daily or retry_after > MAX_RATE_WAIT:
                        self._retire(model, "하루 한도 초과")
                        continue
                    with self._lock:   # 이 모델은 잠깐 쉬고, 그동안 다른 모델로 넘김
                        self.cool[model] = max(self.cool.get(model, 0), time.time() + retry_after)
                    wait = min(wait * 2, 60)
                elif status == 404 or "model_not_found" in msg or "does not exist" in msg:
                    self._retire(model, "모델을 쓸 수 없음")
                elif status == 400 and model not in self.no_reasoning and "reasoning" in msg:
                    self.no_reasoning.add(model)   # 이 모델은 reasoning_effort 미지원 → 끄고 재시도
                elif status == 400 and model not in self.no_json and ("response_format" in msg or "json" in msg):
                    self.no_json.add(model)   # 이 모델은 JSON 모드 미지원 → 끄고 재시도
                elif status in (500, 502, 503, 529) or name in (
                        "APIConnectionError", "APITimeoutError", "InternalServerError", "OverloadedError"):
                    time.sleep(wait)
                    wait = min(wait * 2, 60)
                else:
                    raise
            finally:
                if slot:
                    slot.release()
        with self._lock:
            self.fail_streak += 1
            streak = self.fail_streak
        if streak >= FAIL_STREAK_LIMIT:
            # 계속 실패하면 행동이 전부 무작위로 대체돼 의미 없는 판이 되므로 게임을 멈춤
            raise LLMQuotaError(f"LLM 호출이 {streak}번 연속 실패했어요. 한도가 찬 것 같으니 나중에 다시 시도하세요.")
        raise TimeoutError("LLM 응답이 너무 오래 걸립니다.")


def _retry_after_seconds(err):
    try:
        v = err.response.headers.get("retry-after")
        return float(v) + 1 if v else None
    except Exception:
        return None
