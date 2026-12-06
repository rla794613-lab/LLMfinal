"""마피아 게임 엔진: 사람 1명 + AI 여러 명 (mafia_llm.ipynb 3~4번 셀을 웹용으로 바꾼 것).

노트북의 Game.run()은 처음부터 끝까지 한 번에 도는 반복문이었습니다.
웹에서는 사람 입력을 기다려야 하므로, 게임을 별도 스레드에서 돌리고
사람 차례가 오면 ask_human()에서 웹 입력이 들어올 때까지 기다립니다.
화면에 보여줄 내용은 feed에 쌓고, 각 항목에 '누가 볼 수 있는지(to)'를 붙여 정보를 가립니다.
"""
import json
import os
import queue
import random
import re
import threading
import time
import traceback
import uuid
from collections import Counter, deque
from difflib import SequenceMatcher
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime
from pathlib import Path

from llm import LLMQuotaError

from prompts import (cop_night, discussion, doctor_night, final_defense, fix_josa, mafia_night, medium_night,
                     reply_to, reporter_night, setup_text, spy_night, system_prompt, thug_night, trial_vote,
                     user_prompt, vote)

# ===== 게임 구성 =====
# 판마다 팀별 인원 안에서 직업을 무작위로 나눠 줍니다 (deal_roles). 모두 서로 다른 직업, 시민만 여러 명 가능.
PLAYERS = 10
FIXED_ROLES = ["경찰", "의사"]                           # 시민 팀 핵심 직업: 항상 나옴
MAFIA_SUPPORT = ["스파이"]                               # 마피아 팀 보조 직업 (마피아 말고)
CITIZEN_SPECIAL = ["군인", "정치인", "기자", "건달", "영매", "도굴꾼"]   # 시민 팀 특수 직업
NEUTRAL_ROLES = []                                       # 중립 팀 (아직 없음)
MAFIA_TEAM = ("마피아", "스파이")
ROLES = ["마피아", "마피아", "스파이", "경찰", "의사", "군인", "정치인", "기자", "건달", "시민"]   # 고정 구성 (테스트용)


def team_sizes(n):
    """인원별 (마피아 수, 마피아 팀 보조 수, 중립 수). 마피아 팀은 약 30%."""
    mafia = 1 if n <= 6 else 2
    support = min(len(MAFIA_SUPPORT), max(0, round(n * 0.3) - mafia))
    neutral = min(len(NEUTRAL_ROLES), 1 if n >= 9 else 0)
    return mafia, support, neutral


ALL_ROLES = ["마피아"] + MAFIA_SUPPORT + FIXED_ROLES + CITIZEN_SPECIAL + NEUTRAL_ROLES + ["시민"]


def deal_roles(n, rng):
    """(실제 직업 목록, 공개할 후보 직업 목록). 후보는 판마다 바뀌지 않는 전체 직업 목록이라
    이번 판에 어떤 특수 직업이 실제로 있는지는 아무도 모릅니다.
    (판마다 등장 직업을 미리 공개하는 방식은 실제 게임에서 플레이를 방해한다는 비판으로 폐지돼서 쓰지 않음)"""
    mafia, support, neutral = team_sizes(n)
    roles = ["마피아"] * mafia + rng.sample(MAFIA_SUPPORT, support) + rng.sample(NEUTRAL_ROLES, neutral) + FIXED_ROLES
    slots = n - len(roles)
    if slots < 0:
        raise ValueError(f"{n}명으로는 고정 직업을 다 넣을 수 없습니다.")
    # 모두 서로 다른 직업. 특수 직업이 모자랄 때만 시민이 여러 명 (10명이면 시민은 0~1명)
    pool = CITIZEN_SPECIAL + ["시민"] * max(1, slots - len(CITIZEN_SPECIAL))
    roles += rng.sample(pool, slots)
    return roles, list(ALL_ROLES)


def setup_info(roles, candidates):
    """모두에게 공개되는 판 정보: 팀별 인원과 후보 직업 (실제 직업 구성은 비공개)."""
    bad = sum(r in MAFIA_TEAM for r in roles)
    return {"players": len(roles), "mafia": roles.count("마피아"), "mafia_team": bad,
            "citizen_team": len(roles) - bad - sum(r in NEUTRAL_ROLES for r in roles),
            "neutral": sum(r in NEUTRAL_ROLES for r in roles), "candidates": candidates}
SAVE_LABEL = "아끼기"   # 기자가 취재를 미룰 때 고르는 선택지
NAMES = ["민수", "지은", "현우", "서연", "도윤", "하은", "준호", "유나", "태민", "소희", "재원", "다은"]
PERSONALITIES = [
    "논리적이고 침착함. 근거 없는 주장을 싫어함.",
    "공격적이고 직설적임. 의심 가면 바로 지목함.",
    "소심하고 눈치를 많이 봄. 다수 의견을 따르는 편.",
    "유머러스하고 말이 많음. 분위기를 띄우려 함.",
    "의심이 많고 꼼꼼함. 발언의 모순을 잘 짚음.",
    "감정적이고 직감을 믿음. 느낌으로 판단함.",
    "말수가 적고 핵심만 말함. 결정적인 순간에 의견을 냄.",
    "리더십이 강함. 토론을 정리하고 투표 방향을 제안함.",
    "순진하고 남을 잘 믿음. 설득당하기 쉬움.",
    "냉소적이고 비꼬는 말투. 모두를 의심함.",
    "중재자 성향. 갈등을 줄이고 균형 잡힌 의견을 냄.",
    "관찰력이 좋음. 누가 누구를 감싸는지 잘 봄.",
]

# 사람에게 보여 줄 직업 설명
HUMAN_ROLE_DESC = {
    "마피아": "밤마다 동료와 함께 1명을 제거해요. 낮에는 시민인 척 정체를 숨기세요.",
    "경찰": "밤마다 1명을 조사해 마피아인지 알아낼 수 있어요.",
    "의사": "밤마다 1명을 마피아의 공격에서 보호해요. 자신도 보호할 수 있어요.",
    "군인": "마피아의 공격을 한 번 버틸 수 있어요. 버티면 정체가 공개돼요.",
    "영매": "밤마다 죽은 사람 1명의 직업을 확인해요.",
    "시민": "능력은 없지만, 발언과 투표로 마피아를 찾아내세요.",
    "스파이": "마피아 팀이에요. 밤마다 1명의 직업을 알아내고, 마피아를 찾으면 접선해 서로 정체를 알게 돼요. "
              "직접 죽이지는 못해요.",
    "정치인": "투표권이 2표예요. 투표로 처형될 표를 받아도 정체가 공개될 뿐 죽지 않아요.",
    "기자": "게임 중 한 번, 밤에 1명을 취재하면 다음 날 아침 그 사람의 직업이 모두에게 공개돼요.",
    "건달": "밤마다 1명을 협박해서 다음 날 투표를 못 하게 만들어요.",
    "도굴꾼": "첫날 밤 마피아에게 죽은 사람의 직업을 물려받아요. 첫날 밤 아무도 죽지 않으면 능력 없이 시민 팀으로 싸워요.",
}

LOG_DIR = Path(__file__).parent / "logs"

# 마피아 AI가 낮에 "저는 마피아입니다"처럼 정체를 흘리는 발언 잡아내기
_Q = r"[‘’'\"“”「」『』]?"   # 따옴표로 감싼 경우도 잡기: 제가 ‘경찰’이라며
_B = r"(?<![가-힣])"   # 낱말 앞에서만: "유나가 경찰이라면"의 '나가'를 '내가'처럼 잡지 않게
_NOT = r"(?!\s*아[니닙냐])"   # "제가 경찰이 아닙니다" 같은 부정은 주장이 아님
LEAK_RE = re.compile(_B + r"(저|나|제가|내가|전|난)\s*(는|가)?\s*" + _Q + r"(마피아|스파이)" + _Q
                     # 어미는 바로 붙어야 함 ("마피아 고민"의 '고' 같은 오탐 방지). "스파이이고", "마피아인데" 등
                     + r"(야|입니다|예요|에요|이에요|임|다|라서|거든|맞|이고|고|이며|며|이니까|니까|인데|이지만|지만"
                       r"|이라서|이라고|라고|이야|이다|로서|으로서)(?!면)" + _NOT
                     + r"|동료\s*마피아|" + _B + r"(저|나|제)(와|랑|하고)\s*같은\s*(팀|편)|우리\s*마피아")
# 경찰 주장: "제가 경찰입니다", "저는 ‘경찰’이라고", "제가 어젯밤 유나를 조사한 결과" 등
# (진짜 경찰과 마피아 사칭 담당 말고 다른 사람이 하면 다시 쓰게 하고, evaluate.py에서도 같은 기준으로 셈)
COP_CLAIM_RE = re.compile(
    _B + r"(저|나|제가|내가|저가|전|난)\s*(는|가|이|도)?\s*(진짜\s*|실제로?\s*)?" + _Q + r"경찰" + _Q
    + r"\s*(이|입|이에|예|이라|라고|임|이고|이야|이다|로서|으로서|인데)" + _NOT
    + r"|" + _B + r"(제가|저가|내가|저는|나는)\s*(어젯밤|어제\s*밤|밤에|밤사이)?\s*(\S{1,6}(을|를)\s*)?조사(했|한)")
# 직업 주장: "저는 군인입니다", "제가 ‘의사’예요" 등. 토론이 길어져 옛 발언이 프롬프트에서 빠져도
# 누가 무슨 직업을 주장했는지 코드가 정리해 AI에게 따로 보여 줌 (작은 모델은 긴 기록에서 이걸 잘 못 셈)
CLAIMABLE = ["경찰", "의사", "군인", "정치인", "기자", "건달", "영매", "도굴꾼", "시민"]
ROLE_CLAIM_RE = re.compile(
    _B + r"(저|나|제가|내가|저가|전|난)\s*(는|가|이|도)?\s*(진짜\s*|실제로?\s*)?" + _Q
    + "(" + "|".join(CLAIMABLE) + ")" + _Q
    + r"(이|입|이에|예|이라|라고|임|이고|이야|이다|로서|으로서|인데|이에요|이죠|예요|에요)" + _NOT)
CLAIM_SUMMARY = os.getenv("CLAIM_SUMMARY", "1") != "0"   # 실험용: 0이면 직업 주장 정리를 AI에게 안 보여 줌
# 실험용: 0이면 발언 규칙 검사와 재생성(정체 누설, 조사 결과 왜곡, 경찰 사칭, 길이, 반복)을 끔. JSON·선택지 형식 검사는 유지
VALIDATE = os.getenv("VALIDATE", "1") != "0"
REPEAT_RATIO = 0.6   # 자기 이전 발언과 이 이상 비슷하면 반복으로 보고 다시 쓰게 함
SPEECH_MAX = 150     # 공개 발언 최대 글자 수 (프롬프트는 100자, 약간 여유). 넘으면 다시 쓰게 하고 끝까지 길면 자름


def shorten(speech):
    """앞의 두 문장만 남기고, 그래도 길면 SPEECH_MAX 글자에서 자릅니다."""
    parts = re.split(r"(?<=[.!?…])\s+", speech.strip())
    text = " ".join(parts[:2])
    return text if len(text) <= SPEECH_MAX else text[:SPEECH_MAX - 1].rstrip() + "…"


def is_korean(text):
    """글자의 절반 이상이 한글이면 한국어로 봅니다 (영어 문장에 이름만 한글로 섞인 응답도 걸러냄)."""
    hangul = len(re.findall(r"[가-힣]", text or ""))
    latin = len(re.findall(r"[A-Za-z]", text or ""))
    return hangul > 0 and hangul >= latin


def misreported(speech, results):
    """경찰이 자기 조사 결과와 반대로 말했으면 그 사람 이름을 돌려줍니다.
    results: {조사한 이름: 마피아 팀인지}. '조사'가 들어간 문장만 봄 (남의 주장을 언급하는 문장은 건드리지 않음).
    이름 뒤에 '아니'가 있으면 '마피아 팀 아님', '마피아'만 있으면 '마피아 팀'이라고 말한 것으로 봄."""
    for sentence in re.split(r"(?<=[.!?\n])", speech):
        if "조사" not in sentence:
            continue
        for name, bad in results.items():
            i = sentence.find(name)
            if i < 0:
                continue
            after = sentence[i + len(name):i + len(name) + 40]
            says_not = re.search(r"아니|아닙|아냐|시민", after)
            says_bad = re.search(r"마피아|스파이", after) and not says_not
            if (bad and says_not) or (not bad and says_bad):
                return name
    return None


def parse_json(text):
    """LLM 응답에서 JSON 객체 하나를 뽑아냅니다. 코드블록(```json)도 처리합니다."""
    if not text:
        return None
    text = re.sub(r"```(?:json)?", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        return None
    try:
        data = json.loads(text[start:end + 1])
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def clean_suspicion(raw, names):
    """{"이름": 점수} 중 유효한 이름만 남기고 점수를 0~100 정수로 맞춥니다."""
    if not names or not isinstance(raw, dict):
        return None
    out = {}
    for n in names:
        try:
            out[n] = max(0, min(100, int(float(raw[n]))))
        except (KeyError, TypeError, ValueError):
            pass
    return out or None


class Player:
    is_human = False

    def __init__(self, name, role, personality, llm):
        self.name = name
        self.role = role
        self.orig_role = role   # 처음 받은 직업 (도굴꾼은 첫날 밤 뒤 직업이 바뀜)
        self.personality = personality
        self.llm = llm
        self.alive = True
        self.private_notes = []   # 이 플레이어만 아는 정보
        self.armor = 1 if role == "군인" else 0   # 군인: 공격 1회 방어
        self.used = False   # 기자: 취재를 이미 썼는지
        self.said = []      # 토론에서 한 말 (반복 검사용)
        self.cop_results = {}       # 경찰: {조사한 이름: 마피아 팀인지} (결과를 반대로 말하면 다시 쓰게 함)
        self.no_cop_claim = False   # True면 경찰이라고 주장하면 안 됨 (경찰 아닌 시민 팀, 사칭 담당이 아닌 마피아, 접선한 스파이)

    @property
    def is_mafia(self):
        """밤에 사람을 죽이는 마피아인지"""
        return self.role == "마피아"

    @property
    def on_mafia_team(self):
        """마피아 팀(마피아 + 스파이)인지. 승패와 경찰 조사에 쓰입니다."""
        return self.role in MAFIA_TEAM

    def act(self, instruction, public_log, all_names, setup, options=None, retries=2,
            public=True, suspicion_of=None, talk=False):
        """행동 하나를 수행하고 {"thought","speech","target","suspicion","fallback"}을 돌려줍니다.
        setup: 공개된 판 정보 (setup_info). public=True면 speech가 모두에게 공개되므로 규칙 위반을 검사합니다.
        suspicion_of가 있으면 그 사람들에 대한 의심도 점수도 받습니다."""
        system = system_prompt(self, all_names, setup)
        user = user_prompt(self, public_log, instruction, options)
        soft = None   # 규칙은 지켰지만 너무 길거나 반복인 응답 (끝까지 못 고치면 다듬어서 씀)

        for _ in range(retries):
            try:
                data = parse_json(self.llm.chat(system, user, options))
            except LLMQuotaError:
                raise   # 한도를 다 쓰면 게임을 멈춰야 함
            except Exception:
                traceback.print_exc()   # 일시적 오류: 이번 행동만 무작위로 대신하고 게임은 계속
                break
            if data is None:
                problem = "JSON 객체 하나만 출력하라."
            else:
                speech, thought = str(data.get("speech") or ""), str(data.get("thought") or "")
                target = data.get("target")
                if not (is_korean(speech) and is_korean(thought)):
                    problem = "thought와 speech를 한국어로만 써라."
                elif options and target not in options:
                    problem = "target은 선택지 중 하나의 이름을 정확히 써라."
                elif not VALIDATE:
                    out = {"thought": thought, "speech": shorten(speech) if public else speech,
                           "target": target if options else None,
                           "suspicion": clean_suspicion(data.get("suspicion"), suspicion_of), "fallback": False}
                    if talk:
                        self.said.append(out["speech"])
                    return out
                elif public and self.on_mafia_team and LEAK_RE.search(speech):
                    problem = "speech에서 너나 동료가 마피아 팀이라는 사실을 드러내면 안 된다. 시민인 척하라."
                elif public and self.cop_results and (wrong := misreported(speech, self.cop_results)):
                    truth = "마피아 팀이다" if self.cop_results[wrong] else "마피아 팀이 아니다"
                    problem = f"조사 결과를 반대로 말했다. [나만 아는 정보]대로라면 {wrong}은(는) {truth}. 결과를 그대로 말하라."
                elif public and self.no_cop_claim and COP_CLAIM_RE.search(speech):
                    if self.on_mafia_team:
                        problem = "너는 경찰 사칭 담당이 아니다. 경찰이라고 주장하지 말고 시민으로서 말하라."
                    else:
                        problem = ("너는 경찰이 아니다. 시민 팀이 경찰이라고 주장하면 진짜 경찰의 조사 결과가 묻혀 "
                                   "같은 팀이 손해를 본다. 네 실제 입장에서 말하라.")
                else:
                    out = {
                        "thought": thought,
                        "speech": speech,
                        "target": target if options else None,
                        "suspicion": clean_suspicion(data.get("suspicion"), suspicion_of),
                        "fallback": False,
                    }
                    if public and len(speech) > SPEECH_MAX:
                        problem = f"speech가 너무 길다({len(speech)}자). 2문장, 100자 이내로 줄여라."
                        soft = soft or out
                    elif talk and any(SequenceMatcher(None, speech, s).ratio() >= REPEAT_RATIO for s in self.said):
                        problem = "이전에 네가 한 말과 거의 같다. 같은 말을 반복하지 말고 새로운 근거나 질문을 말하라."
                        soft = out
                    else:
                        if talk:
                            self.said.append(speech)
                        return out
            user += f"\n\n[주의] 직전 응답이 규칙에 맞지 않았다: {problem}"

        if soft:   # 끝까지 못 고쳤지만 규칙 위반은 아니므로 길이만 잘라서 씀 ("..."보다 나음)
            soft["speech"] = shorten(soft["speech"])
            if talk:
                self.said.append(soft["speech"])
            return soft

        # 재시도 실패 시: 게임이 멈추지 않도록 무작위 선택
        return {
            "thought": "(응답 형식 오류로 무작위 선택됨)",
            "speech": "...",
            "target": random.choice(options) if options else None,
            "suspicion": None,
            "fallback": True,
        }


class HumanPlayer(Player):
    is_human = True

    def __init__(self, name, role):
        super().__init__(name, role, "사람 플레이어", llm=None)


class GameAbandoned(Exception):
    """사람이 오래 응답하지 않았거나 게임이 중단됨."""


class Game:
    def __init__(self, llm, human_name, roles=None, seed=None, discussion_turns=2, discussion_seconds=180,
                 vote_seconds=60, discussion_memory=16, max_days=15, workers=4, input_timeout=600, max_timeouts=3,
                 spectator=False, pace=0.0):
        # pace: AI 발언 사이에 사람이 읽을 시간 (글자당 초). 0이면 기다리지 않음 (AI끼리 판·테스트)
        # spectator=True: 사람은 관전만 하고 모든 직업을 AI가 맡음 (AI끼리만 하는 판)
        # vote_seconds: 투표 제한 시간(초). 시간 안에 투표하지 않으면 기권
        # discussion_turns: 하루 토론에서 AI 한 명당 평균 발언 수 (전체 AI 발언 수 = 이 값 × 살아 있는 AI 수)
        # discussion_seconds: 하루 토론 제한 시간(초). 발언 수나 시간 중 먼저 끝나는 쪽에서 투표로 넘어감
        # discussion_memory: 프롬프트에 넣을 최근 토론 발언 수 (None이면 전부)
        # input_timeout: 사람 입력을 기다리는 최대 시간(초). max_timeouts번 연속 응답이 없으면 게임 종료
        self.rng = random.Random(seed)
        self.seed = seed
        self.llm = llm
        self.discussion_turns = discussion_turns
        self.discussion_seconds = discussion_seconds
        self.vote_seconds = vote_seconds
        self.discussion_memory = discussion_memory
        self.max_days = max_days
        self.input_timeout = input_timeout
        self.max_timeouts = max_timeouts

        self.spectator = spectator
        self.tag = None          # 실험 이름 (simulate.py --tag). 평가 때 버전별로 묶는 데 씀
        self.log_dir = None      # 지정하면 이 폴더에 로그 저장
        if roles:   # 직업을 직접 정한 경우 (테스트용): 후보 목록 = 실제 직업
            self.roles = list(roles)
            candidates = list(dict.fromkeys(self.roles))
        else:
            self.roles, candidates = deal_roles(PLAYERS, self.rng)
        self.setup = setup_info(self.roles, candidates)
        ai_pool = [n for n in NAMES if n != human_name]
        n_ai = len(self.roles) - (0 if spectator else 1)
        if n_ai > len(ai_pool) or n_ai > len(PERSONALITIES):
            raise ValueError("인원이 너무 많습니다. NAMES/PERSONALITIES를 늘리세요.")
        shuffled = self.roles[:]
        self.rng.shuffle(shuffled)
        ai_names = self.rng.sample(ai_pool, n_ai)
        personalities = self.rng.sample(PERSONALITIES, n_ai)

        if spectator:
            self.human = HumanPlayer(human_name, "관전")
            self.human.alive = False   # 게임에 참여하지 않음
            self.players = [Player(n, r, p, llm) for n, r, p in zip(ai_names, shuffled, personalities)]
        else:
            self.human = HumanPlayer(human_name, shuffled[0])
            self.players = [self.human] + [Player(n, r, p, llm)
                                           for n, r, p in zip(ai_names, shuffled[1:], personalities)]
        self.rng.shuffle(self.players)
        self.names = [p.name for p in self.players]

        self.public_log = []   # 모든 플레이어(AI 프롬프트)에게 보이는 기록
        self.events = []       # 분석용 전체 기록 (속마음 포함)
        self.feed = []         # 화면에 보여 줄 기록 (to로 볼 수 있는 사람 제한)
        self.lock = threading.RLock()
        self.inbox = queue.Queue()
        self.pending = None    # 지금 사람에게 요청 중인 입력
        self._req = 0
        self.thinking = set()  # 지금 LLM이 생각 중인 AI 이름
        self.phase, self.day_no = "ready", 0
        self.status, self.error, self.result = "running", None, None
        self.suspicion = {}    # {AI 이름: {일차: {이름: 의심도}}}
        self.known = {}        # 사람에게 알려진 다른 사람의 정체 {이름: 표시}
        self.timeouts = 0
        self.stopped = False
        # 자유 토론 상태
        self.chat_open = False
        self.chat_deadline = 0.0
        self.turns_left = 0
        self.vote_requested = False
        self.mentions = deque()   # (대답할 AI, 부른 사람, 그 발언)
        # 직업 능력 상태
        self.contacted = set()    # 마피아와 접선한 스파이 이름
        self.claims = {}          # 공개 발언에서 뽑은 직업 주장 {이름: (직업, 일차)}
        # 일시 정지: running이 꺼져 있으면 AI는 새로 생각하지 않고, 모든 제한 시간도 멈춤
        self.pace = pace
        self.running = threading.Event()
        self.running.set()
        self.pause_started = None
        self.paused_total = 0.0
        self.last_speech = (0.0, 0)   # (마지막 AI 발언 시각, 글자 수): 읽을 시간 계산용
        self.executed = {}        # 투표로 처형된 사람 {이름: 마피아 팀이었는지}
        self.threatened = None    # 건달에게 협박당해 오늘 투표를 못 하는 사람
        self.created = time.time()
        self.pool = ThreadPoolExecutor(max_workers=workers)

        mafia = [p.name for p in self.players if p.is_mafia]
        # 경찰 사칭은 AI 마피아 1명만 맡음 (둘 다 사칭하면 바로 들킴)
        ai_mafia = [p.name for p in self.players if p.is_mafia and not p.is_human]
        self.bluffer = self.rng.choice(ai_mafia) if ai_mafia else None
        for p in self.players:
            if not p.on_mafia_team and p.role != "경찰":
                p.no_cop_claim = True   # 시민 팀은 진짜 경찰만 경찰이라고 말함 (같은 팀을 헷갈리게 할 이유가 없음)
            if p.is_mafia:
                partners = [m for m in mafia if m != p.name]
                if partners:
                    p.private_notes.append(f"당신의 동료 마피아: {', '.join(partners)}")
                if self.bluffer:
                    p.no_cop_claim = p.name != self.bluffer
                    who = "나" if p.name == self.bluffer else self.bluffer
                    p.private_notes.append(fix_josa(f"경찰 사칭 담당: {who} (담당만 경찰이라고 주장할 수 있음)"))
        if self.human.is_mafia:
            for m in mafia:
                if m != human_name:
                    self.known[m] = "동료 마피아"

    # ---------- 스레드 제어 ----------
    def start(self):
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def stop(self):
        self.stopped = True
        self.running.set()   # 일시 정지 중이어도 빠져나오게
        self.inbox.put((None, None))

    # ---------- 일시 정지 ----------
    def clock(self):
        """제한 시간 계산용 현재 시각. 일시 정지 중에는 멈춘 시각에 고정됩니다."""
        return self.pause_started or time.time()

    def pause(self):
        """웹 서버가 호출: 게임을 멈춤. 이미 생각 중인 AI는 끝까지 생각하지만, 결과는 다시 진행할 때 나옵니다."""
        with self.lock:
            if self.status != "running" or self.pause_started:
                return False, "지금은 멈출 수 없어요."
            self.pause_started = time.time()
            self.running.clear()
        self.emit("system", "⏸ 일시 정지했어요. 천천히 기록을 읽고 '계속'을 누르세요.", to=[self.human.name])
        return True, None

    def resume(self):
        """웹 서버가 호출: 멈춘 만큼 토론·투표·입력 제한 시간을 늘려 주고 다시 진행."""
        with self.lock:
            if not self.pause_started:
                return False, "멈춰 있지 않아요."
            dur = time.time() - self.pause_started
            self.chat_deadline += dur
            if self.pending:
                self.pending["deadline"] += dur
            self.paused_total += dur
            self.pause_started = None
            self.running.set()
        self.emit("system", "▶ 다시 진행해요.", to=[self.human.name])
        return True, None

    def wait_if_paused(self):
        while not self.running.wait(0.5):
            if self.stopped:
                raise GameAbandoned()
        if self.stopped:
            raise GameAbandoned()

    def wait_reading(self):
        """직전 AI 발언을 사람이 읽을 시간이 지날 때까지 기다림 (pace가 0이면 바로 진행).
        AI가 다음 말을 생각하는 시간도 읽는 시간에 포함되므로, 생각이 오래 걸리면 더 기다리지 않습니다."""
        if not self.pace or not self.last_speech[1]:
            return
        t, length = self.last_speech
        until = t + min(9.0, 1.5 + length * self.pace)
        while time.time() < until and not self.vote_requested:
            if not self.running.is_set():
                start = time.time()
                self.wait_if_paused()
                until += time.time() - start
            if self.stopped:
                raise GameAbandoned()
            time.sleep(0.2)

    # ---------- 유틸 ----------
    def alive(self):
        return [p for p in self.players if p.alive]

    def get(self, name):
        return next(p for p in self.players if p.name == name)

    def emit(self, kind, text, to=None, actor=None, **kw):
        """화면 피드에 한 줄 추가. to가 있으면 그 사람들에게만 보입니다."""
        if kind not in ("speech", "mafia", "vote"):   # AI가 쓴 말은 그대로 둠
            text = fix_josa(text)
        with self.lock:
            self.feed.append({"id": len(self.feed) + 1, "kind": kind, "text": text, "actor": actor,
                              "to": list(to) if to else None, "day": self.day_no, **kw})

    def public(self, log_line, kind, text, actor=None, **kw):
        """모두에게 공개: AI 프롬프트용 기록 + 화면 피드."""
        if kind != "speech":
            log_line = fix_josa(log_line)
        with self.lock:
            self.public_log.append(log_line)
        self.emit(kind, text, actor=actor, **kw)

    def note(self, player, text):
        """비밀 메모. 사람이면 화면에도 자기에게만 보이게 띄웁니다."""
        text = fix_josa(text)
        player.private_notes.append(text)
        if player.is_human:
            self.emit("private", text, to=[player.name])

    def record(self, **kw):
        with self.lock:
            self.events.append(kw)

    def set_phase(self, phase, day, title):
        with self.lock:
            self.phase, self.day_no = phase, day
        self.emit("phase", title)

    def visible_log(self):
        with self.lock:
            log = list(self.public_log)
        if self.discussion_memory is None:
            return log
        talk_idx = [i for i, line in enumerate(log) if "토론" in line.split("]")[0]]
        drop = set(talk_idx[:-self.discussion_memory]) if self.discussion_memory else set(talk_idx)
        return [line for i, line in enumerate(log) if i not in drop]

    def ai_act(self, player, instruction, options=None, public=True, suspicion_of=None, talk=False):
        if self.stopped:
            raise GameAbandoned()
        self.wait_if_paused()
        with self.lock:
            self.thinking.add(player.name)
        try:
            log = self.visible_log()
            summary = self.claims_summary() if CLAIM_SUMMARY else None
            if summary:
                log.append(summary)
            return player.act(instruction, log, self.names, self.setup, options,
                              public=public, suspicion_of=suspicion_of, talk=talk)
        finally:
            with self.lock:
                self.thinking.discard(player.name)
            for msg in self.llm.take_notices():   # 예: 하루 한도로 모델이 바뀜
                self.emit("system", f"⚙️ {msg}")

    # ---------- 사람 입력 ----------
    def ask_human(self, kind, prompt, options=None, allow_skip=False, timeout=None, on_timeout="random"):
        """사람에게 입력을 요청하고 웹에서 답이 올 때까지 기다립니다.
        kind: "speech"(자유 발언) | "target"(options 중 하나 고르기)
        timeout: 제한 시간(초). on_timeout="none"이면 시간이 지나면 None(기권), "random"이면 무작위 선택."""
        if self.stopped:
            raise GameAbandoned()
        if not self.human.alive:
            return None
        deadline = time.time() + (timeout or self.input_timeout)
        with self.lock:
            self._req += 1
            req_id = self._req
            self.pending = {"id": req_id, "kind": kind, "prompt": prompt, "options": options,
                            "allow_skip": allow_skip, "deadline": deadline, "timed": bool(timeout)}
        value, got = None, False
        try:
            while not got:
                if not self.running.is_set():   # 일시 정지 중에는 제한 시간이 흐르지 않음 (resume이 마감을 늘려 줌)
                    self.wait_if_paused()
                    continue
                with self.lock:
                    if self.pending and self.pending["id"] == req_id:
                        deadline = self.pending["deadline"]
                left = deadline - time.time()
                if left <= 0:
                    break
                try:
                    rid, v = self.inbox.get(timeout=min(left, 0.5))
                except queue.Empty:
                    continue
                if self.stopped:
                    raise GameAbandoned()
                if rid == req_id:
                    value, got = v, True
        finally:
            with self.lock:
                if self.pending and self.pending["id"] == req_id:
                    self.pending = None

        if got:
            self.timeouts = 0
        else:
            self.timeouts += 1
            if self.timeouts >= self.max_timeouts:
                raise GameAbandoned()
            if on_timeout == "none":
                self.emit("system", "시간이 지나 기권 처리되었습니다.", to=[self.human.name])
                return None
            self.emit("system", "응답이 없어 자동으로 진행합니다.", to=[self.human.name])
        if kind == "target":
            return value if value in options else self.rng.choice(options)
        return (value or "").strip()[:300] or None

    def submit(self, req_id, value):
        """웹 서버가 호출: 사람이 보낸 입력을 게임 스레드로 전달."""
        with self.lock:
            p = self.pending
            if not p or p["id"] != req_id:
                return False, "지금은 입력할 차례가 아니에요."
            if p["kind"] == "target" and value not in p["options"]:
                return False, "선택지에 없는 이름이에요."
            if p["kind"] == "speech" and not (value or "").strip() and not p["allow_skip"]:
                return False, "할 말을 입력해 주세요."
            self.pending = None
        self.inbox.put((req_id, value))
        return True, None

    def winner(self):
        """승패 판정. 접선하지 않은 스파이는 시민 쪽 수로 셉니다 (마피아42 규칙).
        그래서 마피아가 모두 죽었을 때 스파이가 접선 전이면 바로 시민 승리, 접선했다면 스파이까지 찾아야 끝납니다."""
        alive = self.alive()
        mafia = sum(p.is_mafia or p.name in self.contacted for p in alive)
        if mafia == 0:
            return "시민"
        if mafia >= len(alive) - mafia:
            return "마피아"
        return None

    # ---------- 밤 ----------
    def mafia_circle(self):
        """밤 회의에 참여하는 사람: 살아 있는 마피아 + 접선한 스파이"""
        return [p for p in self.alive() if p.is_mafia or p.name in self.contacted]

    def rob(self, robber, dead):
        """도굴꾼이 첫날 밤 죽은 사람의 직업을 물려받습니다. 죽은 사람이 없으면 능력 없이 시민 팀으로 남습니다.
        (스파이를 물려받으면 마피아 팀이 됨. 직업 공개는 없고 도굴꾼 본인만 압니다)"""
        if dead is None:
            self.note(robber, "도굴 실패: 첫날 밤 아무도 죽지 않아 물려받을 직업이 없습니다. 능력 없이 시민 팀으로 싸웁니다.")
            return
        role = dead.role
        robber.role = role
        robber.armor = 1 if role == "군인" else 0
        robber.used = False
        robber.no_cop_claim = role != "경찰" and not robber.on_mafia_team
        team = " 이제 마피아 팀입니다! 마피아를 찾아 접선하세요." if robber.on_mafia_team else ""
        self.note(robber, f"도굴 성공! 첫날 밤 죽은 {dead.name}의 직업을 물려받아 이제 당신의 직업은 [{role}]입니다. "
                          f"오늘부터 {role}의 능력을 씁니다.{team}")
        self.record(phase="morning", day=1, actor=robber.name, action="rob", result=role, target=dead.name)

    def contact(self, spy):
        """스파이가 마피아를 찾아내면 서로 정체를 알게 됩니다."""
        with self.lock:
            if spy.name in self.contacted:
                return
            self.contacted.add(spy.name)
        spy.no_cop_claim = bool(self.bluffer)   # 경찰 사칭은 마피아 담당에게 맡김
        mafia = [p for p in self.players if p.is_mafia]
        self.note(spy, f"접선 성공! 마피아는 {', '.join(m.name for m in mafia)}입니다. 이제 이들은 당신의 동료이니 "
                       "의심하거나 투표하지 마세요. 다음 밤부터 마피아 회의를 볼 수 있어요."
                       + (f" 경찰 사칭은 {self.bluffer}이(가) 맡습니다." if self.bluffer else ""))
        for m in mafia:
            self.note(m, f"스파이 {spy.name}이(가) 접선했습니다. 같은 마피아 팀입니다.")
        with self.lock:
            if spy.is_human:
                for m in mafia:
                    self.known[m.name] = "동료 마피아"
            if self.human.is_mafia:
                self.known[spy.name] = "동료 스파이"

    def night(self, n):
        self.set_phase("night", n, f"🌙 {n}일차 밤")
        h = self.human
        alive = self.alive()
        alive_names = [p.name for p in alive]
        mafia = [p for p in alive if p.is_mafia]
        circle_names = [p.name for p in self.mafia_circle()]
        kill_options = [x for x in alive_names if x not in circle_names]
        dead = [p.name for p in self.players if not p.alive]
        human_mafia = h.alive and h.is_mafia

        def others(p):
            return [x for x in alive_names if x != p.name]

        def team_text(t):
            return "마피아 팀입니다" if t.on_mafia_team else "마피아 팀이 아닙니다"

        def mafia_task():
            # AI 마피아가 순서대로 의견을 냄. 사람이 마피아면 최종 결정은 사람이 함
            msgs, kill = [], None
            for m in [p for p in mafia if not p.is_human]:
                res = self.ai_act(m, mafia_night(n, msgs, final=not human_mafia, bluffer=self.bluffer, me=m.name),
                                  kill_options, public=False)
                msgs.append(f"{m.name}: {res['speech']} (지목: {res['target']})")
                kill = res["target"]
                self.emit("mafia", res["speech"], to=circle_names, actor=m.name, target=res["target"])
                self.record(phase="night", day=n, actor=m.name, role=m.role, action="kill", **res)
            return msgs, kill

        def ai_ability(p):
            """AI의 밤 능력. 결과가 아침에 영향을 주면 (종류, 값)을 돌려줍니다."""
            rec = dict(phase="night", day=n, actor=p.name, role=p.role)
            if p.role == "의사":
                res = self.ai_act(p, doctor_night(n), alive_names, public=False)
                self.note(p, f"{n}일차 밤에 {res['target']}을(를) 보호함")
                self.record(**rec, action="save", **res)
                return ("save", res["target"])
            if p.role == "경찰":
                res = self.ai_act(p, cop_night(n), others(p), public=False)
                t = self.get(res["target"])
                p.cop_results[t.name] = t.on_mafia_team
                self.note(p, f"{n}일차 밤 조사 결과: {t.name}은(는) {team_text(t)}")
                self.record(**rec, action="investigate", result=t.on_mafia_team, **res)
            elif p.role == "영매" and dead:
                res = self.ai_act(p, medium_night(n), dead, public=False)
                t = self.get(res["target"])
                self.note(p, f"{n}일차 밤 영매 결과: 죽은 {t.name}의 직업은 {t.role}입니다")
                self.record(**rec, action="medium", result=t.role, **res)
            elif p.role == "스파이":
                res = self.ai_act(p, spy_night(n), others(p), public=False)
                t = self.get(res["target"])
                self.note(p, f"{n}일차 밤 첩보: {t.name}의 직업은 {t.role}입니다")
                self.record(**rec, action="spy", result=t.role, **res)
                if t.is_mafia:
                    self.contact(p)
            elif p.role == "기자" and not p.used:
                res = self.ai_act(p, reporter_night(n), others(p) + [SAVE_LABEL], public=False)
                self.record(**rec, action="report", **res)
                if res["target"] != SAVE_LABEL:
                    p.used = True
                    self.note(p, f"{n}일차 밤 {res['target']}을(를) 취재함. 내일 아침 기사가 나갑니다")
                    return ("scoop", (p.name, res["target"]))
            elif p.role == "건달":
                res = self.ai_act(p, thug_night(n), others(p), public=False)
                self.note(p, f"{n}일차 밤 {res['target']}을(를) 협박함")
                self.record(**rec, action="threat", **res)
                return ("threat", (p.name, res["target"]))
            return None

        def human_ability():
            """사람의 밤 능력 (마피아 제외)."""
            role = h.role
            if role == "의사":
                save = self.ask_human("target", "오늘 밤 보호할 사람을 고르세요. (자신도 가능)", alive_names)
                self.note(h, f"{n}일차 밤에 {save}을(를) 보호함")
                return ("save", save)
            if role == "경찰":
                t = self.get(self.ask_human("target", "조사할 사람을 고르세요.", others(h)))
                self.note(h, f"{n}일차 밤 조사 결과: {t.name}은(는) {team_text(t)}")
                with self.lock:
                    self.known[t.name] = "마피아 팀" if t.on_mafia_team else "시민 팀"
            elif role == "영매" and dead:
                t = self.get(self.ask_human("target", "직업을 확인할 죽은 사람을 고르세요.", dead))
                self.note(h, f"{n}일차 밤 영매 결과: 죽은 {t.name}의 직업은 {t.role}입니다")
                with self.lock:
                    self.known[t.name] = t.role
            elif role == "스파이":
                t = self.get(self.ask_human("target", "직업을 알아낼 사람을 고르세요. 마피아를 찾으면 접선돼요.", others(h)))
                self.note(h, f"{n}일차 밤 첩보: {t.name}의 직업은 {t.role}입니다")
                with self.lock:
                    self.known[t.name] = t.role
                if t.is_mafia:
                    self.contact(h)
            elif role == "기자" and not h.used:
                v = self.ask_human("target", "취재할 사람을 고르세요. 내일 아침 그 사람의 직업이 모두에게 공개돼요. "
                                             f"(게임 중 한 번뿐, 미루려면 '{SAVE_LABEL}')", others(h) + [SAVE_LABEL])
                if v != SAVE_LABEL:
                    h.used = True
                    self.note(h, f"{n}일차 밤 {v}을(를) 취재함. 내일 아침 기사가 나갑니다")
                    return ("scoop", (h.name, v))
            elif role == "건달":
                t = self.ask_human("target", "내일 투표를 못 하게 협박할 사람을 고르세요.", others(h))
                self.note(h, f"{n}일차 밤 {t}을(를) 협박함")
                return ("threat", (h.name, t))
            else:
                msg = ("이미 취재 능력을 썼어요." if role == "기자" else "아침에 첫날 밤 죽은 사람의 직업을 물려받아요." if role == "도굴꾼" else "밤에 쓸 능력이 없어요.")
                self.emit("system", msg + " 아침이 오기를 기다립니다…", to=[h.name])
            return None

        # AI들의 밤 행동은 서로 독립이라 동시에 실행
        mafia_fut = self.pool.submit(mafia_task) if any(not p.is_human for p in mafia) else None
        ability_futs = [self.pool.submit(ai_ability, p) for p in alive
                        if not p.is_human and not p.is_mafia]

        msgs, kill, outcomes = [], None, []
        if h.alive:   # 사람의 밤 행동
            if h.is_mafia:
                if mafia_fut:
                    msgs, kill = mafia_fut.result()   # 동료 의견을 먼저 보여 줌
                prompt = "제거할 사람을 고르세요." + (" 위의 동료 의견을 참고하세요." if msgs else "")
                kill = self.ask_human("target", prompt, kill_options)
                msgs.append(f"{h.name}: (최종 지목: {kill})")
                self.emit("mafia", f"{kill}을(를) 제거하기로 했습니다.", to=circle_names, actor=h.name, target=kill)
                self.record(phase="night", day=n, actor=h.name, role=h.role, action="kill",
                            target=kill, thought="", speech="", fallback=False)
            else:
                outcomes.append(human_ability())

        if mafia_fut and not human_mafia:
            msgs, kill = mafia_fut.result()
        outcomes += [f.result() for f in ability_futs]
        save = next((v for k, v in filter(None, outcomes) if k == "save"), None)
        scoop = next((v for k, v in filter(None, outcomes) if k == "scoop"), None)
        threat = next((v for k, v in filter(None, outcomes) if k == "threat"), None)
        if msgs:
            for name in circle_names:
                m = self.get(name)
                if not m.is_human:
                    m.private_notes.append(f"{n}일차 밤 마피아 회의: " + " / ".join(msgs))

        # 결과 발표
        self.set_phase("morning", n, f"☀️ {n}일차 아침")
        victim = self.get(kill) if kill else None
        if victim is None or kill == save:
            self.public(f"[{n}일차 아침] 밤사이 아무도 죽지 않았습니다.", "system", "밤사이 아무도 죽지 않았습니다.")
            self.record(phase="morning", day=n, killed=None, saved=bool(kill), armor_used=False)
        elif victim.armor > 0:
            victim.armor -= 1
            with self.lock:
                self.known[kill] = "군인"
            self.public(f"[{n}일차 아침] {kill}이(가) 마피아의 공격을 받았지만 버텨냈습니다! ({kill}은(는) 군인입니다)",
                        "system", f"{kill}이(가) 마피아의 공격을 버텨냈습니다! {kill}은(는) 군인입니다.")
            self.record(phase="morning", day=n, killed=None, saved=False, armor_used=True, target=kill)
        else:
            victim.alive = False
            self.public(f"[{n}일차 아침] 밤사이 {kill}이(가) 살해당했습니다.", "death",
                        f"밤사이 {kill}이(가) 살해당했습니다.", actor=kill)
            self.record(phase="morning", day=n, killed=kill, saved=False, armor_used=False)
            if victim.is_human:
                self.emit("death", "당신은 마피아에게 살해당했습니다. 이제부터 관전합니다.", to=[h.name])
        if n == 1:   # 도굴꾼: 첫날 밤 마피아에게 죽은 사람의 직업을 물려받음
            dead_now = victim if victim and not victim.alive else None
            for robber in [p for p in self.alive() if p.role == "도굴꾼"]:
                self.rob(robber, dead_now)
        # 기자의 특종: 기자가 밤을 넘겨 살아 있을 때만 기사가 나감
        if scoop and self.get(scoop[0]).alive:
            t = self.get(scoop[1])
            with self.lock:
                self.known[t.name] = t.role
            self.public(f"[{n}일차 아침] 📰 특종! {t.name}의 직업은 {t.role}입니다.", "news",
                        f"특종! {t.name}의 직업은 [{t.role}]입니다.", actor=t.name)
            self.record(phase="morning", day=n, scoop=t.name, scoop_role=t.role)
        # 건달의 협박: 오늘 낮 투표 금지. 협박당한 사람에게만 알림 (전체 공개 안 함)
        # 건달이 그 밤에 살해당했으면 협박도 무효 (기자의 특종과 같은 규칙)
        self.threatened = None
        if threat and self.get(threat[0]).alive and self.get(threat[1]).alive:
            self.threatened = threat[1]
        if self.threatened:
            self.note(self.get(self.threatened), f"{n}일차: 건달에게 협박을 받아 오늘은 투표할 수 없습니다")

        survivors = ", ".join(p.name for p in self.alive())
        self.public(f"[{n}일차 아침] 생존자: {survivors}", "system", f"생존자: {survivors}")

    # ---------- 낮 ----------
    def speak(self, n, p, speech):
        self.public(f"[{n}일차 토론] {p.name}: {speech}", "speech", speech, actor=p.name)
        self.track_claim(p.name, speech, n)

    def track_claim(self, name, speech, day):
        """공개 발언에서 직업 주장을 뽑아 기록합니다 (마지막 주장이 유효). 경찰은 '조사했다'는 말도 주장으로 봅니다."""
        m = ROLE_CLAIM_RE.search(speech)
        role = m.group(4) if m else ("경찰" if COP_CLAIM_RE.search(speech) else None)
        if role and self.claims.get(name, (None,))[0] != role:
            with self.lock:
                self.claims[name] = (role, day)

    def claims_summary(self):
        """AI 프롬프트에 붙일 직업 주장 정리. 맞직(같은 직업 주장이 둘 이상)과 홀직을 표시합니다."""
        if not self.claims:
            return None
        by_role = {}
        for name, (role, day) in self.claims.items():
            by_role.setdefault(role, []).append((name, day))
        parts = []
        for role in CLAIMABLE:
            if role not in by_role:
                continue
            who = []
            for name, day in by_role[role]:
                p = self.get(name)
                state = "" if p.alive else (f", 처형됨·{'마피아 팀' if self.executed[name] else '마피아 팀 아님'}" if name in self.executed
                                            else ", 사망")
                who.append(f"{name}({day}일차{state})")
            tag = ("맞직: 적어도 한 명은 거짓" if len(who) > 1 and role != "시민"
                   else "맞서는 사람 없음" if role != "시민" else "")
            parts.append(f"{role}: {', '.join(who)}" + (f" [{tag}]" if tag else ""))
        silent = [p.name for p in self.alive() if p.name not in self.claims]
        line = "[직업 주장 정리 (진행자가 공개 발언에서 정리, 사실 확인 아님)] " + " / ".join(parts)
        if silent:
            line += f" / 직업을 밝히지 않은 생존자: {', '.join(silent)}"
        return line

    def human_chat(self, text):
        """웹 서버가 호출: 토론 중 사람이 아무 때나 말하기. 이름이 불린 AI는 다음 차례에 대답합니다."""
        text = (text or "").strip()[:300]
        if not text:
            return False, "할 말을 입력해 주세요."
        h = self.human
        with self.lock:
            if not self.chat_open:
                return False, "지금은 토론 시간이 아니에요."
            if not h.alive:
                return False, "죽은 사람은 말할 수 없어요."
            n = self.day_no
            self.speak(n, h, text)
            self.record(phase="discussion", day=n, actor=h.name, role=h.role,
                        thought="", speech=text, target=None, fallback=False)
            called = [x for x in self.alive() if not x.is_human and x.name in text][:2]
            for m in reversed(called):   # 사람이 부른 AI는 맨 앞으로
                self.mentions.appendleft((m.name, h.name, text))
        return True, None

    def request_vote(self):
        """웹 서버가 호출: 사람이 '투표로 넘어가기'를 누름."""
        with self.lock:
            if not self.chat_open:
                return False, "지금은 토론 시간이 아니에요."
            if not self.human.alive:
                return False, "죽은 사람은 투표를 요청할 수 없어요."
            self.vote_requested = True
        return True, None

    def discuss(self, n):
        """자유 토론: AI가 돌아가며 말하고, 사람은 그 사이 아무 때나 끼어듭니다.
        AI 발언 수 한도 / 제한 시간 / 사람의 투표 요청 중 하나가 되면 끝납니다."""
        ais = [p for p in self.alive() if not p.is_human]
        order = ais[:]
        self.rng.shuffle(order)
        max_turns = self.discussion_turns * len(ais)
        spoken = Counter()
        turns, i = 0, 0
        with self.lock:
            self.mentions.clear()
            self.vote_requested = False
            self.turns_left = max_turns
            self.chat_deadline = time.time() + self.discussion_seconds
            self.chat_open = True
        if self.human.alive:
            self.emit("system", f"자유 토론: 최대 {self.discussion_seconds // 60}분, AI 발언 {max_turns}번. "
                                "언제든 말할 수 있고, '투표로 넘어가기'로 토론을 끝낼 수 있어요.", to=[self.human.name])
        try:
            while True:
                self.wait_if_paused()   # 멈춰 있는 동안은 토론 시간도 흐르지 않음
                if not (turns < max_turns and time.time() < self.chat_deadline and not self.vote_requested):
                    break
                with self.lock:
                    job = self.mentions.popleft() if self.mentions else None
                if job:   # 누가 이름을 불렀으면 그 AI가 먼저 대답
                    p, asker, said = self.get(job[0]), job[1], job[2]
                    res = self.ai_act(p, reply_to(n, asker, said), talk=True)
                else:
                    p = order[i % len(order)]
                    i += 1
                    res = self.ai_act(p, discussion(n, spoken[p.name] + 1, p.role), talk=True)
                spoken[p.name] += 1
                turns += 1
                self.wait_reading()      # 직전 발언을 사람이 다 읽을 때까지 (생각 시간이 짧은 로컬 모델용)
                self.wait_if_paused()    # 생각하는 사이 멈췄다면 발언도 멈춘 뒤에 띄움
                self.speak(n, p, res["speech"])
                self.last_speech = (time.time(), len(res["speech"]))
                self.record(phase="discussion", day=n, actor=p.name, role=p.role, reply=bool(job), **res)
                with self.lock:
                    self.turns_left = max_turns - turns
                    # AI가 다른 AI를 지목하면, 가끔 그 AI가 이어서 반박 (대화가 이어지게)
                    named = [x for x in ais if x is not p and x.name in res["speech"]]
                    if named and not self.mentions and self.rng.random() < 0.5:
                        self.mentions.append((named[0].name, p.name, res["speech"]))
        finally:
            with self.lock:
                self.chat_open = False
                self.turns_left = 0
        if self.vote_requested:
            reason = f"{self.human.name}님이 투표를 요청했습니다."
        elif turns >= max_turns:
            reason = "발언 기회를 모두 사용했습니다."
        else:
            reason = "토론 시간이 끝났습니다."
        self.emit("system", f"{reason} 투표를 시작합니다.")

    def day(self, n):
        self.set_phase("day", n, f"💬 {n}일차 낮 토론")
        h = self.human
        self.discuss(n)

        # 투표: AI들은 동시에 투표하고, 사람도 그동안 고름
        self.set_phase("vote", n, f"🗳️ {n}일차 투표")
        alive = self.alive()
        voters = [p for p in alive if p.name != self.threatened]
        vote_start = time.time()
        if h.alive:
            self.emit("system", f"투표 시간: {self.vote_seconds}초. 시간 안에 고르지 않으면 기권이에요.", to=[h.name])

        def teammates(p):
            """p가 알고 있는 같은 마피아 팀 (마피아는 동료와 접선한 스파이, 접선한 스파이는 마피아)."""
            if p.is_mafia:
                return {x.name for x in self.players if x is not p and (x.is_mafia or x.name in self.contacted)}
            if p.name in self.contacted:
                return {x.name for x in self.players if x.is_mafia}
            return set()

        def ai_vote(p):
            everyone = [x.name for x in alive if x.name != p.name]
            options = [x for x in everyone if x not in teammates(p)] or everyone   # AI는 아는 동료에게 투표하지 않음
            # 마피아 팀은 누가 마피아인지 이미 아니까 '의심도' 대신 '우리 팀에 위협이 되는 정도'를 매김
            return self.ai_act(p, vote(n, options, mafia_team=p.on_mafia_team), options,
                               suspicion_of=options, public=False)

        # 1) 지목 투표 (비밀). 누가 누구를 찍었는지는 공개하지 않고 득표 합계만 공개
        votes = self.collect_votes(n, "vote", voters, ai_vote, vote_start, "처형 후보로 지목할 사람에게 투표하세요.",
                                   lambda: [x.name for x in alive if x.name != h.name])
        tally = Counter()
        for p in voters:
            if votes[p.name]:
                tally[votes[p.name]] += 2 if p.role == "정치인" else 1   # 정치인은 2표 (합계에만 반영돼 누군지 안 드러남)
        if h in voters:
            self.emit("vote", "", actor=h.name, target=votes[h.name], to=[h.name])   # 내 표는 나에게만
        count = tally.most_common()
        totals = ", ".join(f"{name} {k}표" for name, k in count) or "없음"
        self.public(f"[{n}일차 투표] 득표: {totals} (누가 누구를 찍었는지는 비공개)", "system", f"득표: {totals}")

        if not count:
            self.public(f"[{n}일차 투표] 아무도 투표하지 않아 처형이 없습니다.", "system",
                        "아무도 투표하지 않아 처형이 없습니다.")
            self.record(phase="execution", day=n, executed=None)
        elif len(count) > 1 and count[0][1] == count[1][1]:
            self.public(f"[{n}일차 투표] 최다 득표가 동률이라 아무도 처형되지 않습니다.", "system",
                        "최다 득표가 동률이라 아무도 처형되지 않습니다.")
            self.record(phase="execution", day=n, executed=None)
        else:
            self.trial(n, self.get(count[0][0]), voters, teammates)
        self.threatened = None

    def collect_votes(self, n, phase, voters, ai_fn, start, human_prompt, human_options):
        """AI는 동시에, 사람은 화면에서 투표. 제한 시간(+여유 30초) 안에 못 하면 기권(None)."""
        h = self.human
        futs = {p.name: self.pool.submit(ai_fn, p) for p in voters if not p.is_human}
        votes = {}
        if h in voters:
            votes[h.name] = self.ask_human("target", human_prompt, human_options(),
                                           timeout=self.vote_seconds, on_timeout="none")
            self.record(phase=phase, day=n, actor=h.name, role=h.role, target=votes[h.name],
                        thought="", speech="", fallback=False)
        deadline = start + self.vote_seconds + 30
        paused_before = self.paused_total
        for p in voters:
            if p.is_human:
                continue
            try:
                while True:   # 일시 정지한 시간만큼 마감을 늦춤
                    try:
                        res = futs[p.name].result(timeout=0.5)
                        break
                    except FutureTimeout:
                        if self.running.is_set() and time.time() > deadline + (self.paused_total - paused_before):
                            raise
            except FutureTimeout:
                votes[p.name] = None
                self.record(phase=phase, day=n, actor=p.name, role=p.role, target=None,
                            thought="(시간 초과로 기권)", speech="", fallback=True)
                continue
            votes[p.name] = res["target"]
            if res.get("suspicion"):
                self.suspicion.setdefault(p.name, {})[n] = res["suspicion"]
            self.record(phase=phase, day=n, actor=p.name, role=p.role, **res)
        return votes

    def trial(self, n, accused, voters, teammates):
        """최다 득표자: 최후의 반론 → 찬반 투표(비밀). 찬성이 반대 이상이면 처형, 기권은 반대로 셈."""
        h = self.human
        self.set_phase("defense", n, f"⚖️ {n}일차 최후의 반론: {accused.name}")
        if accused.is_human:
            speech = self.ask_human("speech", "최후의 반론이에요. 처형되지 않도록 변론하세요.", allow_skip=True,
                                    timeout=self.vote_seconds, on_timeout="none") or "..."
            res = {"thought": "", "speech": speech, "target": None, "fallback": False}
        else:
            res = self.ai_act(accused, final_defense(n), talk=True)
        self.public(f"[{n}일차 최후의 반론] {accused.name}: {res['speech']}", "speech", res["speech"], actor=accused.name)
        self.track_claim(accused.name, res["speech"], n)
        self.record(phase="defense", day=n, actor=accused.name, role=accused.role, **res)

        self.set_phase("trial", n, f"⚖️ {n}일차 찬반 투표: {accused.name}")
        judges = [p for p in voters if p is not accused and p.alive]

        def ai_judge(p):
            if accused.name in teammates(p):   # 아는 동료는 비밀 투표라 그냥 반대 (LLM 호출 없음)
                return {"thought": "(동료라 반대)", "speech": "", "target": "반대", "suspicion": None, "fallback": False}
            return self.ai_act(p, trial_vote(n, accused.name), ["찬성", "반대"], public=False)

        votes = self.collect_votes(n, "trial_vote", judges, ai_judge, time.time(),
                                   f"{accused.name}의 처형에 찬성하나요? (시간 안에 고르지 않으면 반대)",
                                   lambda: ["찬성", "반대"])
        weight = {p.name: 2 if p.role == "정치인" else 1 for p in judges}
        yes = sum(weight[k] for k, v in votes.items() if v == "찬성")
        no = sum(weight.values()) - yes
        self.public(f"[{n}일차 찬반 투표] {accused.name} 처형: 찬성 {yes}, 반대 {no} (누가 찬성했는지는 비공개)",
                    "system", f"찬반 투표 결과: 찬성 {yes}, 반대 {no}")
        self.record(phase="trial", day=n, accused=accused.name, yes=yes, no=no, was_mafia=accused.on_mafia_team)

        if yes < no:
            self.public(f"[{n}일차 찬반 투표] {accused.name}의 처형이 부결되었습니다.", "system",
                        f"{accused.name}의 처형이 부결되었습니다.")
            self.record(phase="execution", day=n, executed=None, rejected=accused.name)
        elif accused.role == "정치인":
            with self.lock:
                self.known[accused.name] = "정치인"
            self.public(f"[{n}일차 찬반 투표] {accused.name}이(가) 처형될 뻔했지만 정치인이라 살아남았습니다! "
                        f"({accused.name}은(는) 정치인입니다)", "news",
                        f"{accused.name}이(가) 처형될 뻔했지만 정치인이라 살아남았습니다! {accused.name}은(는) 정치인입니다.",
                        actor=accused.name)
            self.record(phase="execution", day=n, executed=None, immune=accused.name)
        else:
            accused.alive = False
            bad = accused.on_mafia_team
            self.public(f"[{n}일차 찬반 투표] {accused.name}이(가) 처형되었습니다.", "death",
                        f"{accused.name}이(가) 처형되었습니다.", actor=accused.name)
            # 처형된 사람의 팀 공개 (직업은 비공개). 밤에 죽은 사람은 공개하지 않음
            verdict = "마피아 팀이었습니다!" if bad else "마피아 팀이 아니었습니다."
            self.public(f"[{n}일차 처형 결과] {accused.name}은(는) {verdict}", "reveal",
                        f"{accused.name}은(는) {verdict}", actor=accused.name, bad=bad)
            with self.lock:
                self.executed[accused.name] = bad
                self.known.setdefault(accused.name, "마피아 팀" if bad else "마피아 팀 아님")
            self.record(phase="execution", day=n, executed=accused.name, was_mafia=bad)
            if accused.is_human:
                self.emit("death", "당신은 투표로 처형되었습니다. 이제부터 관전합니다.", to=[h.name])

    # ---------- 전체 진행 ----------
    def run(self):
        try:
            h = self.human
            self.emit("system", f"{len(self.players)}명이 마을에 모였습니다: {', '.join(self.names)}")
            self.public(f"[게임 시작] {setup_text(self.setup)}", "system", setup_text(self.setup))
            if not self.spectator:
                self.emit("private", f"당신의 직업은 [{h.role}]입니다. {HUMAN_ROLE_DESC[h.role]}", to=[h.name])
            for line in h.private_notes:
                self.emit("private", line, to=[h.name])

            win, n = None, 0
            for n in range(1, self.max_days + 1):
                self.night(n)
                if (win := self.winner()):
                    break
                self.day(n)
                if (win := self.winner()):
                    break
            self.finish(win or "무승부", n)
        except GameAbandoned:
            with self.lock:
                self.status = "abandoned"
            self.save_log(self.partial_result())
        except LLMQuotaError as e:
            with self.lock:
                self.status, self.error = "error", str(e)
            self.save_log(self.partial_result())
        except Exception as e:
            traceback.print_exc()
            with self.lock:
                self.status, self.error = "error", f"{type(e).__name__}: {e}"
            self.save_log(self.partial_result())
        finally:
            with self.lock:
                self.thinking.clear()
                self.pending = None
            self.pool.shutdown(wait=False)

    def finish(self, win, n):
        h = self.human
        team = "마피아" if h.on_mafia_team else "시민"
        won = win == team
        title, desc = self.make_title(won)
        ai = []
        for p in self.players:
            if p.is_human:
                continue
            thoughts = [{"day": e["day"], "phase": e["phase"], "action": e.get("action"),
                         "thought": e.get("thought", ""), "speech": e.get("speech", ""), "target": e.get("target")}
                        for e in self.events
                        if e.get("actor") == p.name and e["phase"] in ("night", "discussion", "vote")]
            sus = [{"day": d, "score": s[h.name]}
                   for d, s in sorted(self.suspicion.get(p.name, {}).items()) if h.name in s]
            ai.append({"name": p.name, "role": p.role, "personality": p.personality, "alive": p.alive,
                       "thoughts": thoughts, "suspicion_of_me": sus})
        result = {
            "winner": win, "days": n, "won": won, "team": team, "title": title, "title_desc": desc,
            "me": {"name": h.name, "role": h.role, "alive": h.alive},
            "players": [{"name": p.name, "role": p.role, "orig_role": p.orig_role, "alive": p.alive, "human": p.is_human}
                        for p in self.players],
            "ai": ai,
            "backend": self.llm.backend, "model": self.llm.model,
            "llm_calls": self.llm.calls, "tokens": self.llm.tokens_in + self.llm.tokens_out,
            "fallbacks": sum(1 for e in self.events if e.get("fallback")),
            "overflow_calls": getattr(self.llm, "overflow_calls", 0), "local_overflow": getattr(self.llm, "local_overflow", 0),
            **self.meta(),
        }
        self.save_log(result)
        with self.lock:
            self.result = result
            self.phase = "end"
        self.emit("end", f"게임 종료! {win} 팀 승리 ({n}일차)")
        with self.lock:
            self.status = "finished"

    def make_title(self, won):
        """엔딩 칭호 (결과 카드용)."""
        h = self.human
        executed = any(e["phase"] == "execution" and e.get("executed") == h.name for e in self.events)
        killed_n1 = any(e["phase"] == "morning" and e.get("killed") == h.name and e["day"] == 1
                        for e in self.events)
        roles = {p.name: p.role for p in self.players}
        my_votes = [e["target"] for e in self.events if e["phase"] == "vote" and e.get("actor") == h.name]
        hits = sum(roles.get(t) in MAFIA_TEAM for t in my_votes)
        if h.on_mafia_team:
            if won and h.alive:
                return "거짓말 9단", "끝까지 정체를 숨기고 마을을 집어삼켰어요."
            if won:
                return "희생한 늑대", "당신은 쓰러졌지만 동료가 승리를 가져왔어요."
            if executed:
                return "들켜버린 늑대", "마을 사람들의 눈을 피하지 못했어요."
            return "아쉬운 늑대", "마을 사람들이 한 수 위였어요."
        if executed:
            return "억울한 시민", "시민인데 마을 사람들 손에 처형당했어요."
        if won and hits >= 2:
            return "명탐정", f"투표로 마피아를 {hits}번이나 지목했어요."
        if won:
            return "마을의 수호자", "마피아를 몰아내고 마을을 지켰어요."
        if killed_n1:
            return "첫날밤의 희생양", "마피아가 가장 먼저 당신을 노렸어요. 위협적이었나 봐요."
        if my_votes and hits == 0:
            return "헛다리 장인", "투표가 마피아를 한 번도 맞히지 못했어요."
        return "속아버린 시민", "마피아의 연기에 넘어가고 말았어요."

    def partial_result(self):
        """게임이 중간에 멈췄을 때 남길 기록."""
        return {
            "status": self.status, "error": self.error, "winner": None, "days": self.day_no,
            "me": {"name": self.human.name, "role": self.human.role, "alive": self.human.alive},
            "players": [{"name": p.name, "role": p.role, "orig_role": p.orig_role, "alive": p.alive, "human": p.is_human}
                        for p in self.players],
            "backend": self.llm.backend, "model": self.llm.model,
            "llm_calls": self.llm.calls, "tokens": self.llm.tokens_in + self.llm.tokens_out,
            "fallbacks": sum(1 for e in self.events if e.get("fallback")),
            **self.meta(),
        }

    def meta(self):
        """평가(evaluate.py)용 정보: 실험 이름, 설정, 걸린 시간, 토큰."""
        return {
            "tag": self.tag, "spectator": self.spectator, "seed": self.seed,
            "duration_sec": round(time.time() - self.created, 1),
            "tokens_in": getattr(self.llm, "tokens_in", 0), "tokens_out": getattr(self.llm, "tokens_out", 0),
            "chain": getattr(self.llm, "chain", None),
            "config": {"discussion_turns": self.discussion_turns, "discussion_seconds": self.discussion_seconds,
                       "vote_seconds": self.vote_seconds, "discussion_memory": self.discussion_memory,
                       "reasoning": getattr(self.llm, "reasoning_effort", None), "roles": self.roles,
                       "candidates": self.setup["candidates"], "claim_summary": CLAIM_SUMMARY, "validate": VALIDATE,
                       "deduction": os.getenv("DEDUCTION", "1") != "0"},
        }

    def save_log(self, result):
        try:
            folder = Path(self.log_dir) if self.log_dir else LOG_DIR
            folder.mkdir(parents=True, exist_ok=True)
            # 동시에 끝난 판끼리 이름이 겹치지 않게 짧은 고유값을 붙임
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]
            suffix = ("_ai" if self.spectator else "") + ("" if result.get("winner") else f"_{self.status}")
            self.log_path = folder / f"web_{stamp}{suffix}.json"
            with open(self.log_path, "w", encoding="utf-8") as f:
                json.dump({**result, "events": self.events, "public_log": self.public_log},
                          f, ensure_ascii=False, indent=2)
        except Exception:
            traceback.print_exc()

    # ---------- 웹에 보낼 상태 ----------
    def state(self, since=0):
        """사람 플레이어 시점의 화면 상태. 남의 비밀 정보는 빼고 보냅니다."""
        with self.lock:
            h = self.human
            events = [e for e in self.feed[since:] if e["to"] is None or h.name in e["to"]]
            return {
                "status": self.status,
                "error": self.error,
                "phase": self.phase,
                "day": self.day_no,
                "events": events,
                "last_id": len(self.feed),
                "me": {"name": h.name, "role": h.role, "alive": h.alive,
                       "desc": HUMAN_ROLE_DESC[h.role], "notes": list(h.private_notes)},
                "players": [{"name": p.name, "alive": p.alive, "me": p is h,
                             "tag": "나" if p is h else self.known.get(p.name)} for p in self.players],
                "pending": ({**self.pending, "seconds_left": max(0, int(self.pending["deadline"] - self.clock()))}
                            if self.pending else None),
                "chat": {"open": self.chat_open, "turns_left": self.turns_left,
                         "seconds_left": max(0, int(self.chat_deadline - self.clock())) if self.chat_open else 0},
                "paused": bool(self.pause_started),
                "thinking": sorted(self.thinking),
                "result": self.result,
            }
