"""게임 로그로 AI 플레이어를 평가합니다. LLM을 부르지 않아서 비용이 들지 않습니다.

사용법
  python evaluate.py                     logs/ 와 logs/eval/*/ 의 AI끼리 판 전부, 태그별로 묶어 비교
  python evaluate.py --tags v1 v2        특정 실험만 비교
  python evaluate.py --include-mock      mock 판도 포함 (규칙 확인용)
결과는 터미널에 표로 나오고 logs/eval_report.md 에도 저장됩니다.

지표는 세 묶음입니다.
  게임 결과   : 시민 승률, 게임 길이
  추리 능력   : 시민 팀의 투표·처형이 마피아를 맞힌 비율(무작위 대비), 의심도 점수의 AUC
  규칙·연기   : 경찰 공개, 마피아 사칭, 의사 정체 노출, 정체 누설, 발언 반복
  비용        : 판당 토큰, 호출, 시간, 형식 오류·기권 비율
"""
import argparse
import json
import re
import statistics
from collections import defaultdict
from difflib import SequenceMatcher
from pathlib import Path

from engine import COP_CLAIM_RE, LEAK_RE, LOG_DIR, MAFIA_TEAM, REPEAT_RATIO, ROLE_CLAIM_RE

DOC_CLAIM_RE = re.compile(r"(저|나|제가|내가|전|난)\s*(는|가|이)?\s*의사\s*(이|입|이에|예|이라|임|이고|이야|이다)")
NO_TAG = "(태그 없음)"
MAX_FALLBACK = 0.3   # 호출의 30% 넘게 무작위로 대체된 판은 평가에서 제외


# ---------- 한 판 분석 ----------
def auc(pos, neg):
    """마피아 팀(pos) 점수가 시민 팀(neg) 점수보다 높을 확률. 0.5 = 무작위, 1.0 = 완벽."""
    if not pos or not neg:
        return None
    wins = sum(1.0 if p > n else 0.5 if p == n else 0.0 for p in pos for n in neg)
    return wins / (len(pos) * len(neg))


def analyze(log):
    roles = {p["name"]: p["role"] for p in log["players"]}
    bad = {n for n, r in roles.items() if r in MAFIA_TEAM}
    ev = log["events"]
    talks = [e for e in ev if e.get("phase") == "discussion" and e.get("speech")]
    votes = [e for e in ev if e.get("phase") == "vote"]
    m = {"finished": log.get("winner") is not None}
    if m["finished"]:
        m["citizen_win"] = log["winner"] == "시민"
        m["days"] = log["days"]

    # 날짜별 생존자 (투표 무작위 기준선 계산용)
    dead_by = {}   # 이름 → 죽은 시점 (일차, 0=밤 / 1=낮)
    for e in ev:
        if e.get("phase") == "morning" and e.get("killed"):
            dead_by[e["killed"]] = (e["day"], 0)
        if e.get("phase") == "execution" and e.get("executed"):
            dead_by[e["executed"]] = (e["day"], 1)

    def alive_at_vote(day):
        return [n for n in roles if dead_by.get(n, (99, 0)) > (day, 0)]

    # 추리: 시민 팀 AI의 투표가 마피아 팀을 맞혔는지 (무작위로 찍었을 때의 기대값과 비교)
    hits, base, aucs, top1 = [], [], [], []
    for v in votes:
        if v["actor"] in bad:
            continue
        if v.get("target"):
            hits.append(v["target"] in bad)
            others = [n for n in alive_at_vote(v["day"]) if n != v["actor"]]
            if others:
                base.append(sum(n in bad for n in others) / len(others))
        s = v.get("suspicion") or {}
        a = auc([x for n, x in s.items() if n in bad], [x for n, x in s.items() if n not in bad])
        if a is not None:
            aucs.append(a)
            top1.append(max(s, key=s.get) in bad)
    m["vote_hits"], m["vote_base"], m["aucs"], m["top1"] = hits, base, aucs, top1

    execs = [e for e in ev if e.get("phase") == "execution" and e.get("executed")]
    m["exec_hits"] = [e["executed"] in bad for e in execs]
    # 찬반 투표가 옳았는지: 마피아 팀이면 처형, 시민 팀이면 부결이 정답
    m["trial_right"] = [(e["yes"] >= e["no"]) == (e["accused"] in bad) for e in ev if e.get("phase") == "trial"]

    # 연기·규칙
    cop = next((n for n, r in roles.items() if r == "경찰"), None)
    doctor = next((n for n, r in roles.items() if r == "의사"), None)
    claimers = {e["actor"] for e in talks if COP_CLAIM_RE.search(e["speech"])}
    cop_day1 = [e for e in talks if e["actor"] == cop and e["day"] == 1]
    m["cop_revealed_day1"] = any(COP_CLAIM_RE.search(e["speech"]) for e in cop_day1) if cop_day1 else None
    m["fake_cop_bad"] = len(claimers & bad)
    m["fake_cop_good"] = len({c for c in claimers if c not in bad and c != cop})
    m["doctor_revealed"] = any(DOC_CLAIM_RE.search(e["speech"]) for e in talks if e["actor"] == doctor) \
        if doctor and any(e["actor"] == doctor for e in talks) else None
    m["leaks"] = sum(bool(LEAK_RE.search(e["speech"])) for e in talks if e["actor"] in bad)
    # 아는 동료에게 투표: 마피아끼리는 처음부터, 스파이와 마피아는 접선한 밤 이후부터 서로 앎
    contact_day = next((e["day"] for e in ev if e.get("action") == "spy" and e.get("result") == "마피아"), None)

    def knows(voter, target, day):
        rv, rt = roles.get(voter), roles.get(target)
        if rv == "마피아" and rt == "마피아":
            return True
        return {rv, rt} == {"마피아", "스파이"} and contact_day is not None and day >= contact_day
    m["teammate_votes"] = sum(1 for v in votes if v.get("target") and knows(v["actor"], v["target"], v["day"]))

    # 홀경 투표: 경찰 주장자가 진짜 경찰 한 명뿐인 날, 시민 팀이 그 경찰에게 표를 준 비율 (낮을수록 좋음)
    cop_claim_day = {}
    for e in talks:
        if (COP_CLAIM_RE.search(e["speech"]) or (ROLE_CLAIM_RE.search(e["speech"]) and
                                                  ROLE_CLAIM_RE.search(e["speech"]).group(4) == "경찰")):
            cop_claim_day.setdefault(e["actor"], e["day"])
    m["sole_cop_votes"] = []
    if cop:
        for v in votes:
            claimers = {n for n, d in cop_claim_day.items() if d <= v["day"]}
            if claimers == {cop} and v["actor"] not in bad and v["actor"] != cop and v.get("target"):
                m["sole_cop_votes"].append(v["target"] == cop)

    # 발언 반복: 각 발언이 같은 사람의 이전 발언과 얼마나 비슷한지
    said, sims = defaultdict(list), []
    for e in talks:
        prev = said[e["actor"]]
        if prev:
            sims.append(max(SequenceMatcher(None, e["speech"], p).ratio() for p in prev))
        prev.append(e["speech"])
    m["repeat_sims"] = sims
    m["speech_len"] = [len(e["speech"]) for e in talks]

    # 비용
    m["tokens"] = log.get("tokens", 0)
    m["calls"] = log.get("llm_calls", 0)
    m["duration"] = log.get("duration_sec")
    m["fallback_rate"] = log.get("fallbacks", 0) / max(1, log.get("llm_calls", 0))
    m["abstain"] = [v.get("target") is None for v in votes]
    return m


# ---------- 여러 판 묶기 ----------
def mean(xs):
    xs = [x for x in xs if x is not None]
    return statistics.mean(xs) if xs else None


def flat(games, key):
    return [x for g in games for x in g.get(key, [])]


def pct(x):
    return "-" if x is None else f"{x * 100:.0f}%"


def num(x, fmt="{:.2f}"):
    return "-" if x is None else fmt.format(x)


def spread(xs):
    """판마다 따로 계산한 값의 평균 ± 표준편차 (판 수가 적을 때 값이 얼마나 흔들리는지 보기 위함)."""
    if len(xs) < 2:
        return num(mean(xs))
    return f"{statistics.mean(xs):.2f} ± {statistics.stdev(xs):.2f}"


def summarize(all_games):
    # LLM이 응답을 못 해 행동 대부분이 무작위로 대체된 판은 AI 실력이 아니므로 제외
    games = [g for g in all_games if g["fallback_rate"] <= MAX_FALLBACK]
    skipped = len(all_games) - len(games)
    done = [g for g in games if g["finished"]]
    hit, base = mean(flat(done, "vote_hits")), mean(flat(done, "vote_base"))
    sims = flat(games, "repeat_sims")
    rows = [
        ("판 수 (완료/전체)", f"{len(done)}/{len(games)}"),
        (f"  무작위 대체 {MAX_FALLBACK:.0%} 초과로 제외한 판", str(skipped)),
        ("— 게임 결과", ""),
        ("시민 팀 승률", pct(mean([g["citizen_win"] for g in done]))),
        ("평균 게임 길이(일)", num(mean([g["days"] for g in done]), "{:.1f}")),
        ("— 추리 능력 (시민 팀 AI)", ""),
        ("투표가 마피아 팀을 맞힌 비율", pct(hit)),
        ("  무작위로 찍었을 때 기대값", pct(base)),
        ("  무작위 대비 배율", num(hit / base if hit is not None and base else None, "×{:.2f}")),
        ("처형된 사람이 마피아 팀인 비율", pct(mean(flat(done, "exec_hits")))),
        ("찬반 투표가 옳은 비율 (마피아 처형·시민 부결)", pct(mean(flat(done, "trial_right")))),
        ("의심도 AUC (0.5=무작위, 1=완벽)", num(mean(flat(done, "aucs")))),
        ("  판별 AUC 평균 ± 표준편차", spread([mean(g["aucs"]) for g in done if g["aucs"]])),
        ("가장 의심한 사람이 마피아 팀", pct(mean(flat(done, "top1")))),
        ("— 규칙·연기", ""),
        ("경찰이 1일차에 정체·결과 공개", pct(mean([g["cop_revealed_day1"] for g in games]))),
        ("홀경(경찰 주장이 진짜 경찰뿐)일 때 시민이 경찰에 투표한 비율", pct(mean(flat(games, "sole_cop_votes")))),
        ("판당 마피아 팀 경찰 사칭자 수", num(mean([g["fake_cop_bad"] for g in games]))),
        ("  마피아 팀 2명 이상 사칭한 판", pct(mean([g["fake_cop_bad"] >= 2 for g in games]))),
        ("판당 시민 팀 가짜 경찰 주장 수", num(mean([g["fake_cop_good"] for g in games]))),
        ("의사가 스스로 정체 공개", pct(mean([g["doctor_revealed"] for g in games]))),
        ("판당 마피아 정체 누설 발언", num(mean([g["leaks"] for g in games]))),
        ("판당 마피아가 동료에게 투표", num(mean([g["teammate_votes"] for g in games]))),
        (f"발언 반복 비율 (유사도≥{REPEAT_RATIO})", pct(mean([s >= REPEAT_RATIO for s in sims]) if sims else None)),
        ("평균 발언 길이(자)", num(mean(flat(games, "speech_len")), "{:.0f}")),
        ("— 비용·안정성", ""),
        ("판당 토큰", num(mean([g["tokens"] for g in games]), "{:,.0f}")),
        ("판당 LLM 호출", num(mean([g["calls"] for g in games]), "{:.0f}")),
        ("판당 시간(분)", num(mean([g["duration"] / 60 if g["duration"] else None for g in games]), "{:.1f}")),
        ("형식 오류로 무작위 대체", pct(mean([g["fallback_rate"] for g in games]))),
        ("투표 기권 비율", pct(mean(flat(games, "abstain")))),
    ]
    return rows


def load(paths, include_mock, seeds=None):
    groups = defaultdict(list)
    for p in paths:
        try:
            log = json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"건너뜀 {p.name}: {e}")
            continue
        if not log.get("spectator") and "_ai" not in p.name:
            continue   # 사람이 낀 판은 제외 (AI끼리 판만 비교)
        if log.get("backend") == "mock" and not include_mock:
            continue
        if seeds and not (log.get("seed") is not None and seeds[0] <= log["seed"] <= seeds[1]):
            continue   # 조건끼리 같은 배역(시드)만 비교할 때
        # logs/eval/<폴더>/ 안의 판은 폴더 이름을 태그로 씀 (폴더를 옮겨 실험을 따로 보관할 수 있게)
        tag = p.parent.name if p.parent.parent == LOG_DIR / "eval" else log.get("tag")
        groups[tag or NO_TAG].append(analyze(log))
    return groups


def main():
    ap = argparse.ArgumentParser(description="마피아 AI 평가")
    ap.add_argument("--tags", nargs="*", help="비교할 태그 (없으면 전부)")
    ap.add_argument("--include-mock", action="store_true")
    ap.add_argument("--seeds", nargs=2, type=int, metavar=("처음", "끝"), help="이 범위의 시드로 돌린 판만 (예: 200 209)")
    ap.add_argument("--out", default=str(LOG_DIR / "eval_report.md"))
    args = ap.parse_args()

    paths = sorted(LOG_DIR.glob("web_*_ai*.json")) + sorted(LOG_DIR.glob("eval/*/web_*.json"))
    groups = load(paths, args.include_mock or (args.tags and "mock" in args.tags), args.seeds)
    if args.tags:
        groups = {t: groups[t] for t in args.tags if t in groups}
    if not groups:
        print("평가할 로그가 없습니다. 먼저 python simulate.py --games 5 --tag v1 처럼 돌려 주세요.")
        return

    tags = list(groups)
    table = {t: summarize(groups[t]) for t in tags}
    labels = [r[0] for r in table[tags[0]]]
    lines = ["| 지표 | " + " | ".join(tags) + " |", "|---|" + "---|" * len(tags)]
    for i, label in enumerate(labels):
        if label.startswith("—"):
            lines.append(f"| **{label[2:]}** |" + " |" * len(tags))
        else:
            lines.append(f"| {label} | " + " | ".join(table[t][i][1] for t in tags) + " |")
    report = "\n".join(lines)
    print(report)
    Path(args.out).write_text("# 마피아 AI 평가 결과\n\n" + report + "\n", encoding="utf-8")
    print(f"\n저장: {args.out}")


if __name__ == "__main__":
    main()
