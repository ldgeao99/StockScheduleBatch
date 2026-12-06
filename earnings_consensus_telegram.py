"""영업이익 주간 컨센서스 상향/하향 폭 1% 이상 종목을 텔레그램으로 전송.

금요일 또는 그 이전 마지막 한국증시 영업일의 다음 날 07:00 KST.
--dry-run은 조회/출력만, --scheduled는 실행일 판정 후 실행한다.
"""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import subprocess
import time
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP

import requests
from market_holidays import load_calendar
from crawler_schedule import update_my_schedule

try:
    from google.cloud import firestore
except Exception:
    firestore = None

URL = "https://comp.wisereport.co.kr/earnings/e1030001.aspx"
KST = timezone(timedelta(hours=9))
MIN_CHANGE = Decimal("1")
HISTORY_DIR = Path(__file__).resolve().parent / "logs" / "earnings_consensus"
TASK_NAME = "[earnings_consensus_telegram] 주간 영업이익 컨센서스 텔레그램 전송"
FIREBASE_KEY_PATH = "stockcalender-13042-firebase-adminsdk-fbsvc-18b1748d9a.json"


def init_firestore():
    """다른 배치와 동일한 Firestore 초기화. 키가 없거나 실패하면 None(기록만 생략)."""
    if not firestore or not os.path.exists(FIREBASE_KEY_PATH):
        return None
    try:
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = FIREBASE_KEY_PATH
        return firestore.Client(project="stockcalender-13042")
    except Exception as e:
        print(f"[earnings] Firestore 초기화 실패(로그/일정 기록 생략): {e}", file=sys.stderr)
        return None


def log_result(db, status, sent, message):
    """crawler_logs 에 실행 결과 기록(다른 배치와 동일 컬렉션/필드). best-effort."""
    if db is None:
        return
    try:
        db.collection("crawler_logs").add({
            "timestamp": firestore.SERVER_TIMESTAMP,
            "status": status,
            "task_name": TASK_NAME,
            "added_count": sent,
            "skipped_count": 0,
            "message": message,
        })
    except Exception as e:
        print(f"[earnings] 로그 기록 실패: {e}", file=sys.stderr)


def fetch_consensus_html():
    """진단에서 확인된 curl로 조회하며 일시적 실패만 최대 3회 시도한다."""
    delays = (5, 15)
    for attempt in range(1, 4):
        started = time.monotonic()
        print(f"[earnings] WiseReport curl 조회 {attempt}/3 시작", flush=True)
        try:
            result = subprocess.run(
                ["curl", "--disable", "--silent", "--show-error", "--location",
                 "--proto", "=https", "--proto-redir", "=https", "--retry", "0",
                 "--connect-timeout", "10", "--max-time", "30",
                 "--write-out", "\n%{http_code}", URL],
                capture_output=True, timeout=35, check=False,
            )
        except subprocess.TimeoutExpired:
            code, status, body = 28, "000", b""
        except OSError:
            raise RuntimeError("WiseReport 조회에 필요한 curl을 실행할 수 없습니다.") from None
        else:
            code = result.returncode
            body, separator, raw_status = result.stdout.rpartition(b"\n")
            status = raw_status.decode("ascii", errors="replace") if separator else "000"
        elapsed = time.monotonic() - started
        if code == 0 and status == "200":
            print(f"[earnings] WiseReport curl 조회 {attempt}/3 성공: "
                  f"HTTP {status}, {len(body)} bytes, 소요 {elapsed:.2f}초", flush=True)
            return body.decode("utf-8-sig")
        # curl 6/7: DNS/연결 실패, 18: 불완전 응답, 28: timeout,
        # 52/55/56: 빈 응답/송수신 오류. 인증서 및 접근 거부는 재시도하지 않는다.
        retryable = code in (6, 7, 18, 28, 52, 55, 56) or (
            code == 0 and status in ("500", "502", "503", "504")
        )
        print(f"[earnings] WiseReport curl 조회 {attempt}/3 실패: "
              f"exit {code}, HTTP {status}, 소요 {elapsed:.2f}초", flush=True)
        if not retryable or attempt == 3:
            raise RuntimeError(f"WiseReport 조회 실패: curl exit {code}, HTTP {status}")
        delay = delays[attempt - 1]
        print(f"[earnings] {delay}초 후 조회 재시도", flush=True)
        time.sleep(delay)


def weekly_run_date(friday, is_session):
    """금요일부터 거슬러 올라가 첫 개장일을 반환한다."""
    if friday.weekday() != 4:
        raise ValueError("기준일은 금요일이어야 합니다.")
    day = friday
    for _ in range(60):
        if day.weekday() < 5 and is_session(day):
            return day
        day -= timedelta(days=1)
    raise RuntimeError("60일 이내 한국증시 영업일을 찾지 못했습니다.")


def scheduled_run_date(today):
    """수집 파일의 휴장을 우선 적용하고 XKRX 달력으로 누락을 보완."""
    import exchange_calendars as xcals

    friday = today + timedelta(days=(4 - today.weekday()) % 7)
    calendar = xcals.get_calendar(
        "XKRX", start=(friday - timedelta(days=90)).isoformat(),
        end=(friday + timedelta(days=7)).isoformat(),
    )
    collected = {}

    def is_session(day):
        if day.year not in collected:
            try:
                data = load_calendar("KR", day.year)
            except FileNotFoundError:
                data = {"holidays": []}
            collected[day.year] = {item["date"] for item in data["holidays"]}
        if day.isoformat() in collected[day.year]:
            return False
        # 달력 범위 밖/로딩 오류는 실패로 처리하고 전송하지 않는다.
        return calendar.is_session(day.isoformat())

    return weekly_run_date(friday, is_session)


def load_dotenv():
    path = Path(__file__).with_name(".env")
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip())


def parse_rows(html, direction="up"):
    if direction not in ("up", "down"):
        raise ValueError("direction은 up 또는 down이어야 합니다.")
    match = re.search(r"var\s+changeTnd\s*=\s*(\[.*?\]);", html, re.S)
    if not match:
        raise ValueError("changeTnd 데이터가 없습니다. 페이지 구조를 확인하세요.")
    raw = re.sub(r"\bid\s*:\s*'([^']*)'", r'"id":"\1"', match.group(1))
    raw = re.sub(r"\bdest\s*:", '"dest":', raw)
    data = json.loads(raw)
    if len(data) != 4 or data[1].get("id") != "TB1":
        raise ValueError("영업이익 데이터 구조가 변경되었습니다.")
    rows = data[1]["dest"][0 if direction == "up" else 1]
    result = []
    for row in rows:
        if len(row) != 10:
            raise ValueError("영업이익 행의 열 개수가 변경되었습니다.")
        # 네 번째 열은 목표주가. 목표주가가 없는 종목은 양방향 모두 제외.
        if row[3] is None or not row[3].strip():
            continue
        change = Decimal(row[7].replace(",", ""))
        profit = Decimal(row[5].replace(",", ""))
        if not change.is_finite() or not profit.is_finite():
            raise ValueError("유효하지 않은 영업이익 또는 변화율입니다.")
        # 표시 반올림 이전의 원본 값으로 1% 이상 판정.
        if (direction == "up" and change >= MIN_CHANGE) or (
                direction == "down" and change <= -MIN_CHANGE):
            result.append((row[1].split("|", 1)[1], profit, change))
    return sorted(result, key=lambda item: item[2], reverse=direction == "up")


def build_messages(rows, now=None, direction="up"):
    if direction not in ("up", "down"):
        raise ValueError("direction은 up 또는 down이어야 합니다.")
    label = "상향" if direction == "up" else "하향"
    threshold = "1%" if direction == "up" else "-1%"
    date = (now or datetime.now(KST)).astimezone(KST).strftime("%Y-%m-%d")
    header = (
        f"✅ 영업이익 추정치 {label}종목 정리({date} 조회)\n\n"
        f"- 1주 전 대비 추정치 {threshold} 이상 {label} 종목\n"
        "(기업명/ 예상 영업이익/ 전주대비)"
    )
    lines = []
    for name, profit, change in rows:
        amount = profit.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        percent = change.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
        lines.append(f"{name}/ {amount:,.0f}억/ {percent:+.1f}%")
    if not lines:
        lines = ["해당 종목이 없습니다."]
    messages = []
    current = header
    for line in lines:
        # Telegram의 4096자 제한보다 여유 있게, 행 단위로 분할.
        if len(current) + len(line) + 1 > 3500:
            messages.append(current)
            current = header + "\n(계속)"
        current += "\n" + line
    messages.append(current + "\n\n출처: " + URL)
    footer = "\n\n- 매주 토요일 오전 7시 전송, 금요일 휴장 시 직전 영업일의 다음 날 오전 7시로 앞당겨 전송"
    return [message + footer for message in messages]


def send_message(token, chat_id, message):
    # 예외에 봇 토큰이 포함된 URL을 노출하지 않는다.
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message,
                  "link_preview_options": {"is_disabled": True}},
            timeout=30,
        )
    except requests.RequestException:
        raise RuntimeError("Telegram 요청 실패") from None
    if response.status_code != 200:
        raise RuntimeError(f"Telegram HTTP {response.status_code}")
    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError("Telegram 전송이 거부되었습니다.")
    return payload["result"]["message_id"]


def save_sent_message(message, message_id, sent_at=None):
    """성공한 메시지마다 UTF-8 파일 저장. 후속 전송 실패 시에도 기존 기록 유지."""
    sent_at = (sent_at or datetime.now(KST)).astimezone(KST)
    directory = HISTORY_DIR / sent_at.strftime("%Y-%m-%d")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{sent_at:%H%M%S_%f}_{message_id}.txt"
    with path.open("x", encoding="utf-8") as history:
        history.write(f"전송 시각(KST): {sent_at.isoformat()}\n"
                      f"Telegram message_id: {message_id}\n\n{message}\n")
    return path


def main():
    """실행 결과(성공/실패)를 crawler_logs 에 남긴다. 전송일이 아니면 기록하지 않는다."""
    db = init_firestore()
    update_my_schedule(db, __file__, display_name=TASK_NAME)
    try:
        result = run()
    except Exception as e:
        log_result(db, "FAILED", 0, f"주간 컨센서스 전송 실패: {type(e).__name__}: {e}")
        raise
    if result:
        log_result(db, "SUCCESS", result["sent"], result["message"])


def run():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--scheduled", action="store_true",
                        help="한국증시 휴장에 맞춰 실행일을 판정")
    args = parser.parse_args()
    if args.scheduled:
        today = datetime.now(KST).date()
        target = scheduled_run_date(today - timedelta(days=1)) + timedelta(days=1)
        if today != target:
            print(f"[earnings] 오늘은 전송일이 아닙니다. 예정일: {target} 07:00 KST")
            return None
    load_dotenv()
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not args.dry_run and (not token or not chat_id):
        raise RuntimeError("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 미설정")
    html = fetch_consensus_html()
    up_rows = parse_rows(html, "up")
    down_rows = parse_rows(html, "down")
    now = datetime.now(KST)
    messages = (build_messages(up_rows, now, "up")
                + build_messages(down_rows, now, "down"))
    if not args.dry_run:
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    for message in messages:
        if args.dry_run:
            print(message)
        else:
            message_id = send_message(token, chat_id, message)
            path = save_sent_message(message, message_id)
            print(f"[earnings] 전송 기록 저장: {path}")
    summary = (f"1% 이상 상향 {len(up_rows)}종목 / 1% 이상 하향 {len(down_rows)}종목, "
               f"메시지 {len(messages)}건 전송 완료")
    print(f"[earnings] 1% 이상 상향 {len(up_rows)}종목 / "
          f"1% 이상 하향 {len(down_rows)}종목, "
          f"{'미리보기 완료' if args.dry_run else '전송 완료'}")
    if args.dry_run:
        return None
    return {"sent": len(messages), "message": summary}


if __name__ == "__main__":
    main()
