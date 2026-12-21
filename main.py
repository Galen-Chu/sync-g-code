import argparse
import json
import os
import sys
import time
import zoneinfo
from datetime import datetime, timedelta
from pathlib import Path

from google import genai
from google.genai import errors as genai_errors
from google.genai import types

# gemini-1.5-pro 已下線（API 回傳 404），此處需使用現行支援的模型
# 備援鏈：依序嘗試，前一個重試耗盡才換下一個。過載（503）通常是單一模型
# 容量吃緊，換模型常即可成功；免費層額度亦按模型分開計算。
# 皆為 Stable、未公告下線日（AI Studio docs/models、docs/deprecations，2026-12-22 查）
MODELS = (
    "gemini-3.6-flash",       # 主模型（維持原本輸出風格）
    "gemini-3.8-flash",       # 同級較新 Flash，免費層可用
    "gemini-3.5-flash-lite",  # 輕量末位備援，品質略低但較少過載
)
# 檔名日期對齊台灣日曆天（Actions runner 是 UTC，跨日會差一天）
TZ = zoneinfo.ZoneInfo("Asia/Taipei")

# 輸出契約：Obsidian_Library 的 raw/reports/ 檔名規則
# {date}_{Stream}_{標題}.md / .json，日期取自檔名前綴
STREAM = "G_Code_Navigator"
TITLE = "每日導航"
# 每日筆記回存進本 repo（git 當長期檔案庫，作法同 panopticon-g-code 的
# data/monitor）：CI 的 archive 步驟 commit 回 main；Library 端 import-reports
# 管線直接由這裡抓取——免 token、無 artifact 14 天保留期限制
OUT_DIR = Path(__file__).resolve().parent / "data" / "reports"

# 自癒補缺：每次執行除了今天，也回頭補最近 LOOKBACK_DAYS 天缺的日報
# （實例：2026-12-10 Gemini 503 重試耗盡、2026-12-01 排程未觸發）。
# 今天＋前 2 天＝3 個日期，對齊 Library 端 import-reports 的 --backfill 3
# （抓來源最近 3 個日期）——補出來的日子保證會被入庫
LOOKBACK_DAYS = 2
# 回存 repo 模型自 2026-12-11 起；更早的日子已經由 artifact 入庫 Library，
# 本 repo 雖無檔案也不回頭補（Library 先查再寫會跳過，只是白花 API 額度）。
# 2026-12-10 兩邊都缺，故從這天起算
SELF_HEAL_SINCE = "2026-12-10"

# 每個模型的錯誤處理（重試耗盡即換 MODELS 下一個，換模型時不等待）：
# - 5xx 過載／上游錯誤：指數退避重試 2 次（60s、120s）。單一模型曾連續
#   503 超過 17 分鐘（2026-12-21），同模型久等不如換模型；三個模型最壞
#   合計約 9 分鐘
# - 429 限流：每分鐘額度約 60 秒內滾動恢復，等 90 秒重試 1 次；仍 429
#   多半是該模型每日額度用罄——免費層額度按模型計，換模型即可
# - 其他錯誤（404 模型下線、403 非免費層等）與回應格式錯誤：直接換模型
OVERLOAD_CODES = {500, 502, 503, 504}
OVERLOAD_RETRIES_PER_MODEL = 2
BACKOFF_BASE_SECONDS = 60
BACKOFF_MAX_SECONDS = 300
RATE_LIMIT_RETRIES_PER_MODEL = 1
RATE_LIMIT_WAIT_SECONDS = 90

RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "quote_en": {"type": "string", "description": "Awakening quote in English, one line"},
        "quote_zh": {"type": "string", "description": "覺醒金句，繁體中文，一行"},
        "guidance": {"type": "string", "description": "今日導航建議，繁體中文，約 100 字"},
    },
    "required": ["quote_en", "quote_zh", "guidance"],
}


def season_of(today: str) -> str:
    month = int(today[5:7])
    if 3 <= month <= 5:
        return "春"
    if 6 <= month <= 8:
        return "夏"
    if 9 <= month <= 11:
        return "秋"
    return "冬"


def build_prompt(today: str) -> str:
    return f"""
    今天是 {today}。
    你是一位「Spiritual G-Code」導航員，擅長結合量子力學、神經科學與古老靈性智慧。
    請根據今天的能量特質（包含當前{season_of(today)}季的律動），為「先行者」提供：
    1. 一句覺醒金句 (Bilingual: English & Traditional Chinese)。
    2. 一段約 100 字的今日導航建議，幫助高敏感族群將感知轉化為力量。
    請注意語氣要理性、具有技術感且接地氣，避免過度虛幻的詞彙。
    """


class AllModelsFailed(RuntimeError):
    """MODELS 備援鏈全部失敗。"""


def call_model(client: genai.Client, model: str, today: str,
               config: types.GenerateContentConfig) -> dict:
    """單一模型含重試；重試耗盡或不可重試的錯誤即 raise，交由呼叫端換模型。"""
    overload_retries = 0
    rate_limit_retries = 0
    while True:
        try:
            response = client.models.generate_content(
                model=model, contents=build_prompt(today), config=config
            )
            data = json.loads(response.text)
            missing = [k for k in RESPONSE_SCHEMA["required"] if not data.get(k)]
            if missing:
                raise ValueError(f"回應缺少欄位：{', '.join(missing)}")
            usage = getattr(response, "usage_metadata", None)
            if usage:
                print(
                    f"Token 用量（{model}）：prompt={getattr(usage, 'prompt_token_count', '?')} "
                    f"output={getattr(usage, 'candidates_token_count', '?')} "
                    f"total={getattr(usage, 'total_token_count', '?')}"
                )
            return data
        except genai_errors.APIError as e:
            code = getattr(e, "code", None)
            if code == 429 and rate_limit_retries < RATE_LIMIT_RETRIES_PER_MODEL:
                rate_limit_retries += 1
                wait = RATE_LIMIT_WAIT_SECONDS
                kind = "限流（429）"
                count = f"{rate_limit_retries}/{RATE_LIMIT_RETRIES_PER_MODEL}"
            elif code in OVERLOAD_CODES and overload_retries < OVERLOAD_RETRIES_PER_MODEL:
                overload_retries += 1
                wait = min(BACKOFF_BASE_SECONDS * (2 ** (overload_retries - 1)),
                           BACKOFF_MAX_SECONDS)
                kind = f"暫時性錯誤（HTTP {code}）"
                count = f"{overload_retries}/{OVERLOAD_RETRIES_PER_MODEL}"
            else:
                raise
            print(f"{model} {kind}，{wait} 秒後重試（{count} 次重試）…", file=sys.stderr)
            time.sleep(wait)


def generate_spiritual_content(client: genai.Client, today: str) -> tuple:
    """依 MODELS 順序嘗試，回傳 (data, 實際使用的模型)。"""
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=RESPONSE_SCHEMA,
    )
    errors = []
    for i, model in enumerate(MODELS):
        try:
            data = call_model(client, model, today, config)
        except (genai_errors.APIError, json.JSONDecodeError, ValueError) as e:
            code = getattr(e, "code", None)
            reason = f"HTTP {code}" if code is not None else f"{type(e).__name__}: {e}"
            errors.append(f"{model}（{reason}）")
            nxt = f"，改用 {MODELS[i + 1]}" if i + 1 < len(MODELS) else ""
            print(f"{model} 失敗（{reason}）{nxt}", file=sys.stderr)
            continue
        if i > 0:
            print(f"已由備援模型 {model} 產出（主模型 {MODELS[0]} 失敗）")
        return data, model
    hint = ""
    if any("HTTP 429" in err for err in errors):
        hint = ("持續 429 通常代表每日額度用罄（免費層，或金鑰與其他專案共用）——"
                "可至 AI Studio 檢查用量；")
    print(
        f"所有模型皆失敗：{'、'.join(errors)}。{today} 內容缺文；{hint}"
        f"下次排程會自動補缺（{LOOKBACK_DAYS} 天內），或手動 dispatch 指定 date 補產。",
        file=sys.stderr,
    )
    raise AllModelsFailed("、".join(errors))


def render_markdown(today: str, data: dict) -> str:
    return f"""---
created: {today}
tags:
  - g-code-navigator
  - daily-report
status: generated
---

# G-Code Navigator 每日導航 ({today})

> {data["quote_en"]}
> {data["quote_zh"]}

## 今日導航建議

{data["guidance"]}
"""


def render_json(today: str, data: dict, model: str) -> str:
    payload = {
        "meta": {
            "schema_version": 1,
            "report_id": "gcode-navigator",
            "date": today,
            "generated_at": datetime.now(TZ).isoformat(timespec="seconds"),
            "producer": "sync-g-code",
            "source_chain": "gemini",
            "model": model,
        },
        "quote": {"en": data["quote_en"], "zh": data["quote_zh"]},
        "guidance": data["guidance"],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def report_paths(day: str) -> list:
    stem = f"{day}_{STREAM}_{TITLE}"
    return [OUT_DIR / (stem + suffix) for suffix in (".md", ".json")]


def report_exists(day: str) -> bool:
    return all(p.exists() for p in report_paths(day))


def write_files(today: str, data: dict, model: str) -> list:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    files = []
    for path, text in zip(report_paths(today),
                          (render_markdown(today, data), render_json(today, data, model))):
        # 契約：UTF-8 無 BOM、LF 換行
        path.write_bytes(text.replace("\r\n", "\n").encode("utf-8"))
        files.append(path)
    return files


def parse_date(value: str) -> str:
    """argparse type：YYYY-MM-DD，且不可晚於台灣今天。"""
    try:
        day = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise argparse.ArgumentTypeError(f"日期格式須為 YYYY-MM-DD：{value!r}")
    if day > datetime.now(TZ).date():
        raise argparse.ArgumentTypeError(f"不可補產未來日期：{value}")
    return day.isoformat()


def plan_dates(explicit: str | None, force: bool) -> list:
    """決定這次要產出的日期（新到舊，今天優先）。

    - 指定 --date：只處理該日（手動補產），不自癒；
    - 未指定：今天＋前 LOOKBACK_DAYS 天中缺的（不早於 SELF_HEAL_SINCE）；
    - 先查再寫：已存在即跳過，除非 --force（與 Library 端冪等語義一致，
      避免同日重跑覆寫掉已入庫版本）。
    """
    if explicit:
        candidates = [explicit]
    else:
        today = datetime.now(TZ).date()
        candidates = [(today - timedelta(days=n)).isoformat()
                      for n in range(LOOKBACK_DAYS + 1)]
        candidates = [d for d in candidates if d >= SELF_HEAL_SINCE]
    plan = []
    for day in candidates:
        if report_exists(day) and not force:
            print(f"已存在，跳過：{day}")
        else:
            plan.append(day)
    return plan


def main():
    parser = argparse.ArgumentParser(description="Sync G-Code 每日導航產生器")
    parser.add_argument("--date", type=parse_date,
                        help="補產指定日期 YYYY-MM-DD（台灣日曆天）；省略＝今天＋自動補缺")
    parser.add_argument("--force", action="store_true",
                        help="已存在仍重新產出並覆寫")
    args = parser.parse_args()

    plan = plan_dates(args.date, args.force)
    if not plan:
        print("無待產日期。")
        return

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("環境變數 GEMINI_API_KEY 未設定，請檢查 GitHub Actions 的 secret")
    client = genai.Client(api_key=api_key)

    failed = []
    for i, day in enumerate(plan):
        print(f"正在解碼 {day} 的 G-Code...")
        try:
            data, model = generate_spiritual_content(client, day)
        except Exception as e:
            # 重試已耗盡＝API 此刻不可用，其餘日期多半也會失敗——
            # 不再空等，留給下次排程自癒（已產出的日期照常回存）
            failed = plan[i:]
            print(f"{day} 產出失敗（{type(e).__name__}）；"
                  f"本次未完成：{', '.join(failed)}", file=sys.stderr)
            break
        print(render_markdown(day, data))
        for path in write_files(day, data, model):
            print(f"已輸出：{path}")

    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
