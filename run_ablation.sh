#!/usr/bin/env bash
# 기법별 제거 실험: 조건 4개 × 20판 (같은 시드). 중간에 멈춰도 비교할 수 있게 5판씩 번갈아 돌림.
# 실행: bash run_ablation.sh    평가: python evaluate.py --tags abl-full abl-noval abl-noded abl-nosum
cd "$(dirname "$0")"
export PYTHONIOENCODING=utf-8 LLM_BACKEND=ollama LLM_MODEL=gpt-oss-16k LLM_FALLBACK_MODELS=ollama:gpt-oss-16k
export DISCUSSION_TURNS=1
for chunk in 0 1 2 3; do
  seed=$((200 + chunk * 5))
  for cond in full noval noded nosum; do
    case $cond in
      full)  v=1; d=1; s=1 ;;
      noval) v=0; d=1; s=1 ;;
      noded) v=1; d=0; s=1 ;;
      nosum) v=1; d=1; s=0 ;;
    esac
    echo "=== $(date +%H:%M) $cond seed $seed ==="
    VALIDATE=$v DEDUCTION=$d CLAIM_SUMMARY=$s python simulate.py --games 5 --seed $seed --tag abl-$cond --quiet
  done
done
echo ABLATION_DONE
