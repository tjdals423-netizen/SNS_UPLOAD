"""업로드 봇 본체.

  python run.py          계속 실행 (시트를 주기적으로 확인)
  python run.py --once   한 번만 확인하고 종료
"""
import logging
import os
import re
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

from sns import captions, fb_comments, hints, notify, watchdog
from sns.config import PLATFORM_KO, PLATFORMS, TMP_DIR, load_config, setup_logging
from sns.google_client import (
    cleanup,
    download,
    download_image_jpeg,
    file_id_from_url,
    is_local_path,
    owner_services,
    public_image,
    temp_drive_file,
)
from sns.sheet import RESULT_COLS, STATUS_COL, Sheet
from sns import ig_manual
from sns.uploaders import meta, threads, tiktok, youtube

log = logging.getLogger("bot")
LOCK_TIMEOUT = timedelta(hours=2)
RETRY_AFTER = timedelta(minutes=1)   # 실패하면 1분 뒤 다시 (사용자 지정 2026-11-07, 예전 10분)
HOST = socket.gethostname()
PC_LABEL = HOST  # 알림에 보이는 PC 이름. main() 에서 설정(pc_names)으로 바꿈


def pc_label(cfg) -> str:
    """config.yaml 의 pc_names(컴퓨터 이름 → 표시 이름), 없으면 pc_name_default, 그것도 없으면 컴퓨터 이름."""
    return (cfg.get("pc_names") or {}).get(HOST) or cfg.get("pc_name_default") or HOST


def parse_platforms(cfg, raw: str, account: str | None = None) -> list[str]:
    labels = cfg.get("platform_labels", {})
    out = []
    for part in re.split(r"\s*,\s*", raw or ""):
        p = labels.get(part.strip())
        if p and p not in out:
            out.append(p)
    # 설정에서 끈 플랫폼은 폼에서 체크해도 건너뜀
    off = set(cfg.get("disabled_platforms") or [])
    # 계정별로 끈 플랫폼 (그 계정에 연결이 없는 플랫폼 등)
    off |= set((cfg.get("account_disabled_platforms") or {}).get(account) or [])
    # 인스타 스토리: 인스타를 올리는 계정이면 같이 (폼에는 칸이 없음)
    story = cfg.get("instagram_story") or {}
    # 인스타를 직접 올리는 계정(ig_manual)은 스토리도 사람이 앱에서 공유
    if ("instagram" in out and story.get("enabled") and account in (story.get("accounts") or [])
            and not ig_manual.is_manual(cfg, account)):
        out.append("instagram_story")
    return [p for p in PLATFORMS if p in out and p not in off]


def fail_count(cell: str) -> int:
    m = re.match(r"실패(\d+)", cell or "")
    return int(m.group(1)) if m else 0


def retry_due(status: str) -> bool:
    """'일부실패|시각' 이면 마지막 시도 후 RETRY_AFTER 가 지났는지."""
    try:
        return datetime.now() - datetime.fromisoformat(status.split("|")[1]) >= RETRY_AFTER
    except Exception:
        return True


def pending_platforms(cfg, row, platforms) -> list[str]:
    due = retry_due(row.values.get(STATUS_COL, ""))
    todo = []
    for p in platforms:
        cell = row.values.get(RESULT_COLS[p], "")
        # 스토리는 이번에 인스타도 올리는 줄에만 처음 붙음 (스토리 칸이 비었는데 인스타를 안 올리면 건너뜀).
        # 스토리 기능을 켜기 전에 끝났거나 인스타가 재시도 한도를 넘긴 옛 줄의 영상이 한꺼번에 올라가지 않게 (2026-11-10)
        if p == "instagram_story" and not cell and "instagram" not in todo:
            continue
        if not cell or (due and cell.startswith("실패") and fail_count(cell) < cfg.get("max_retries", 3)):
            todo.append(p)
    return todo


def build_comment(cfg, raw: str) -> str:
    """댓글 칸에 숫자만 쓰면 comment_template 의 {번호} 자리에 넣어줌."""
    raw = (raw or "").strip()
    tpl = cfg.get("comment_template") or ""
    if tpl and raw.isdigit():
        return tpl.replace("{번호}", raw)
    return raw


def is_locked(status: str) -> bool:
    if not status.startswith("처리중"):
        return False
    try:
        _, host, t = status.split("|")[:3]
        ts = datetime.fromisoformat(t)
        if host == HOST and ts < STATE["started"]:
            return False  # 이 PC 의 봇이 재시작되기 전에 하던 건 → 이어서 처리
        return datetime.now() - ts < LOCK_TIMEOUT
    except Exception:
        return False


def check_sender(cfg, v: dict) -> str:
    """허용된 사람이 낸 폼인지. 문제가 있으면 이유 문장, 괜찮으면 빈 문자열.

    - 텔레그램 /upload 로 들어온 줄(영상 칸이 PC 경로)은 봇이 직접 쓴 것이라 통과
    - allowed_emails 가 비어 있으면 검사 안 함
    """
    allowed = {e.strip().lower() for e in (cfg.get("allowed_emails") or []) if e and e.strip()}
    if not allowed or is_local_path(v.get(cfg["sheet"]["columns"]["video"], "")):
        return ""
    # 이 기능을 켜기 전에 낸 폼(이메일 수집 전)은 검사하지 않음
    since = cfg.get("allowed_emails_since")
    ts = fb_comments.parse_form_time(v.get("타임스탬프", ""))
    if since and ts and ts < datetime.fromisoformat(str(since)):
        return ""
    col = cfg["sheet"]["columns"].get("email", "이메일 주소")
    if col not in v:
        return f"시트에 '{col}' 열이 없어요 → 폼 설정에서 '이메일 주소 수집'을 켜 주세요"
    email = (v.get(col) or "").strip().lower()
    if email not in allowed:
        return f"허용되지 않은 이메일 ({email or '이메일 없음'})"
    return ""


def process_row(cfg, drive, sheet, row) -> None:
    cols = cfg["sheet"]["columns"]
    v = row.values
    account = cfg.get("account_labels", {}).get(v.get(cols["account"], "").strip())
    platforms = parse_platforms(cfg, v.get(cols["platforms"], ""), account)
    if not account or not platforms or not v.get(cols["video"]):
        return
    if v.get(STATUS_COL, "").startswith("차단"):
        return
    todo = pending_platforms(cfg, row, platforms)
    if not todo or is_locked(v.get(STATUS_COL, "")):
        return
    blocked = check_sender(cfg, v)
    if blocked:
        sheet.write(row, STATUS_COL, f"차단|{blocked}")
        log.warning("%d행 차단: %s", row.number, blocked)
        notify.send(cfg, f"🚫 {row.number}행 폼 제출을 업로드하지 않고 건너뛰었어요.\n이유: {blocked}")
        return

    sheet.write(row, STATUS_COL, f"처리중|{HOST}|{datetime.now().isoformat(timespec='seconds')}")
    log.info("%d행 처리 시작: 계정 %s, %s", row.number, account, ",".join(todo))

    path = None
    file_id = None
    thumb_path = None
    thumb_id = None
    results = {}
    fix_hints = []
    raw_comment = v.get(cols.get("comment", "댓글"), "")
    comment = build_comment(cfg, raw_comment)
    # 인스타는 고정 문구를 항상 사용 (설정이 비어 있으면 공통 댓글)
    ig_comment = (cfg.get("instagram_comment") or "").strip() or comment
    per = cfg.get("account_instagram_comment") or {}
    if account in per:   # 계정별 (일본 계정은 "" = 댓글 안 담, 2026-12-05)
        ig_comment = (per[account] or "").strip()
    text_for_tiktok = ""
    local = is_local_path(v[cols["video"]])  # 텔레그램 /upload 로 들어온 PC 폴더 영상
    try:
        if local:
            path = Path(v[cols["video"]].strip())
            if not path.exists():
                raise FileNotFoundError(f"영상 파일이 없습니다: {path}")
        else:
            file_id = file_id_from_url(v[cols["video"]].split(",")[0])
            path = download(drive, file_id, TMP_DIR)
        raw_thumb = v.get(cols.get("thumbnail", "썸네일"), "")
        if raw_thumb and any(p in todo for p in ("instagram", "facebook")):
            try:
                thumb_id = file_id_from_url(raw_thumb.split(",")[0])
                thumb_path = download_image_jpeg(drive, thumb_id, TMP_DIR)
            except Exception as e:
                log.warning("썸네일 준비 실패: %s", e)
        text = captions.build(
            cfg,
            v.get(cols["yt_title"], ""),
            v.get(cols["body"], ""),
            v.get(cols["tiktok_body"], ""),
            todo,
        )
        text_for_tiktok = text["tiktok"]
        for p in todo:
            watchdog.beat()
            try:
                if p == "youtube":
                    # 일본 계정은 레시피를 DM 대신 캡션으로 알려 줘서 유튜브 설명에도 본문(캡션)을 넣음 (2026-12-05)
                    yt_desc = text["instagram"] if account in (cfg.get("youtube_description_accounts") or []) else ""
                    res = youtube.upload(cfg, account, path, text["youtube"], yt_desc)
                    if comment:
                        youtube.add_pending(account, res, comment)
                        res += f" (댓글: {cfg.get('youtube', {}).get('comment_wait_minutes', 180)}분 안에 공개하면 자동)"
                elif p == "instagram" and ig_manual.is_manual(cfg, account):
                    res = manual_instagram(cfg, account, path, text["instagram"], ig_comment, row.number)
                elif p == "instagram":
                    with public_image(drive, thumb_path) as cover_url:
                        res = meta.upload_instagram(cfg, account, path, text["instagram"], ig_comment, cover_url, drive)
                elif p == "instagram_story":
                    res = meta.upload_instagram_story(cfg, account, path, TMP_DIR, drive)
                elif p == "facebook":
                    res = meta.upload_facebook(cfg, account, path, text["facebook"], comment, thumb_path)
                elif p == "threads":
                    if local:  # 쓰레드는 공개 URL 이 필요해서 드라이브에 잠깐 올렸다가 지움
                        with temp_drive_file(drive, path) as tmp_id:
                            res = threads.upload(cfg, account, drive, tmp_id, text["threads"], comment)
                    else:
                        res = threads.upload(cfg, account, drive, file_id, text["threads"], comment)
                else:
                    res = tiktok.upload(cfg, account, path, text["tiktok"])
                cell = f"완료 {res}"
            except Exception as e:
                log.exception("%s 업로드 실패", p)
                prev = fail_count(row.values.get(RESULT_COLS[p], ""))
                cell = f"실패{prev + 1}: {str(e)[:300]}"
                fix_hints.append(hints.for_failure(p, account, str(e)))
            results[p] = cell
            sheet.write(row, RESULT_COLS[p], cell)
    except Exception as e:
        log.exception("%d행 준비 실패", row.number)
        fix_hints.append(hints.for_failure("google", account, str(e)))
        for p in todo:
            prev = fail_count(row.values.get(RESULT_COLS[p], ""))
            results[p] = f"실패{prev + 1}: {str(e)[:300]}"
            sheet.write(row, RESULT_COLS[p], results[p])
    finally:
        # 내려받은 임시 파일만 지움 (PC 폴더의 원본 영상은 절대 지우지 않음)
        for f in ((None if local else path), thumb_path):
            if f and f.exists():
                try:
                    f.unlink()
                except OSError:
                    pass

    ok = all(r.startswith("완료") for r in results.values())
    now = datetime.now().isoformat(timespec="seconds")
    sheet.write(row, STATUS_COL, "완료" if ok else f"일부실패|{now}")

    # 모두 끝났으면 드라이브 원본 정리
    mode = cfg.get("drive_cleanup", "delete")
    if ok and mode in ("delete", "trash"):
        for fid in (file_id, thumb_id):
            if not fid:
                continue
            try:
                cleanup(drive, fid, mode)
            except Exception as e:
                log.warning("드라이브 정리 실패: %s", e)

    lines = [f"{'✅' if ok else '⚠️'} 계정 {account} 업로드 ({row.number}행)"]
    for p, r in results.items():
        lines.append(f"• {PLATFORM_KO[p]}: {r}")
    if not ok:
        for h in dict.fromkeys(h for h in fix_hints if h):
            lines.append("\n" + h)
        lines.append(f"\n실패한 건 1분 간격으로 최대 {cfg.get('max_retries', 3)}번까지 자동 재시도합니다. 바로 다시 하려면 시트의 해당 결과 칸을 지우세요.")
    notify.send(cfg, "\n".join(lines))
    story_share_reminder(cfg, account, results.get("instagram", ""))
    if results.get("tiktok", "").startswith("완료 초안") and text_for_tiktok:
        notify.send(cfg, f"📋 틱톡 본문 ({account}) — 길게 눌러 복사하세요")
        notify.send(cfg, text_for_tiktok)


def manual_instagram(cfg, account: str, path, caption: str, comment: str, row_no: int) -> str:
    """인스타를 직접 올리는 계정 (사용자 지정 2026-11-27, 레시피 계정): 봇은 안 올리고 영상·본문을 텔레그램으로
    보낸 뒤, 앱에서 올린 릴스를 찾아 댓글만 담 (sns/ig_manual.py)."""
    hours = ig_manual.wait_hours(cfg)
    notify.send(cfg, f"📲 {account} 인스타는 직접 올려 주세요 ({row_no}행)\n"
                     "아래 영상을 저장해서 인스타 앱으로 올리고, 다음 메시지의 본문을 복사해 붙여 넣으면 돼요.\n"
                     f"올리면 {hours:.0f}시간 안에 봇이 찾아서 댓글을 달아요"
                     + (f": {comment}" if comment else " (댓글 문구가 없어서 댓글은 안 달아요)"))
    note = notify.send_video(cfg, path, f"{account} {row_no}행 영상")
    if note:
        notify.send(cfg, f"⚠️ {note}. 드라이브나 PC에서 영상을 옮겨 주세요.")
    notify.send(cfg, caption)
    ig_manual.add(account, comment, row_no)
    return f"직접 올리기 (영상·본문 텔레그램으로 보냄, 올리면 {hours:.0f}시간 안에 댓글 자동)"


def story_share_reminder(cfg, account: str, ig_result: str) -> None:
    """릴스가 방금 올라갔으면 릴스 열기 버튼 + 스토리 공유 방법을 텔레그램으로 (사용자 지정 2026-11-13).
    앱에서 공유 → 스토리에 추가로 올려야 스토리에 '게시물 보기'가 떠서 (API는 릴스를 스토리로 공유하지 못함)."""
    conf = cfg.get("instagram_story_share") or {}
    if not conf.get("enabled") or account not in (conf.get("accounts") or []) or not ig_result.startswith("완료"):
        return
    m = re.search(r"https://www\.instagram\.com/\S+", ig_result)
    if not m:
        return
    notify.send(cfg, f"📲 {account} 릴스를 스토리로 공유해 주세요\n"
                     "1. 아래 [릴스 열기] 누르기 (인스타 앱에서 열려요. 그 계정으로 바꿔 둔 상태여야 해요)\n"
                     "2. 릴스 오른쪽 종이비행기(공유) 누르기\n"
                     "3. '스토리에 추가' 누르기\n"
                     "4. 오른쪽 아래 '내 스토리' 누르기\n"
                     "→ 스토리에 '게시물 보기'가 떠서 누르면 이 릴스로 넘어가요",
                buttons=[("릴스 열기", m.group(0))])


def needs_work(cfg, row) -> bool:
    """process_row 가 실제로 무언가 할 줄인지 (빈 줄·끝난 줄은 일꾼을 만들지 않음)."""
    cols = cfg["sheet"]["columns"]
    v = row.values
    account = cfg.get("account_labels", {}).get(v.get(cols["account"], "").strip())
    platforms = parse_platforms(cfg, v.get(cols["platforms"], ""), account)
    if not account or not platforms or not v.get(cols["video"]) or v.get(STATUS_COL, "").startswith("차단"):
        return False
    return bool(pending_platforms(cfg, row, platforms)) and not is_locked(v.get(STATUS_COL, ""))


def _run_group(cfg, headers, rows) -> None:
    """한 계정의 줄들을 차례로 처리. 구글 연결은 스레드끼리 같이 쓰면 안 돼서 일꾼마다 새로 만듦."""
    drive, sheets = owner_services()
    sheet = Sheet(sheets, cfg)
    sheet.headers = list(headers)
    for row in rows:
        if STOP.is_set():
            return  # /shutdown: 하던 행까지만 끝내고 종료
        watchdog.beat()
        try:
            process_row(cfg, drive, sheet, row)
        except Exception:
            log.exception("%d행 처리 중 오류", row.number)


POOL: ThreadPoolExecutor | None = None
ACTIVE: dict[str, object] = {}   # 계정 → 지금 올리고 있는 일꾼 (Future)


def busy() -> bool:
    return any(not f.done() for f in ACTIVE.values())


def wait_uploads() -> None:
    """올리고 있는 줄이 다 끝날 때까지 (/shutdown·--once 때)."""
    for f in list(ACTIVE.values()):
        f.result()


def run_once(cfg) -> None:
    """시트를 보고, 지금 안 올리고 있는 계정의 줄만 일꾼에게 맡긴다 (끝날 때까지 기다리지 않음).
    예전엔 한 번 맡긴 줄들이 다 끝나야 시트를 다시 봐서, 몇 분 간격으로 넣은 다른 계정 줄이
    앞 계정이 끝날 때까지 기다렸음 (2026-11-15: 4계정을 4분 간격으로 넣었더니 하나씩 올라감)."""
    global POOL
    drive, sheets = owner_services()
    sheet = Sheet(sheets, cfg)
    rows = sheet.read()
    # 계정이 다른 줄은 동시에 올림. 같은 계정 줄은 차례대로 (같은 계정에 한꺼번에 올리면 막히기 쉬움)
    groups: dict[str, list] = {}
    for row in rows:
        if needs_work(cfg, row):
            groups.setdefault(row.values.get(cfg["sheet"]["columns"]["account"], "").strip(), []).append(row)
    if POOL is None:
        POOL = ThreadPoolExecutor(max_workers=max(1, int(cfg.get("parallel_uploads", 4))))
    for account, g in groups.items():
        f = ACTIVE.get(account)
        if f is not None and not f.done():
            continue   # 이 계정은 올리는 중 — 남은 줄은 끝난 뒤 다음 확인 때
        ACTIVE[account] = POOL.submit(_run_group, cfg, sheet.headers, g)
    if busy():
        return   # 아래 정리 작업은 올리는 게 다 끝난 뒤에 (같은 시트·토큰을 동시에 건드리지 않게)
    for msg in youtube.flush_pending(cfg):
        notify.send(cfg, msg)
    try:
        for msg in ig_manual.flush(cfg):
            notify.send(cfg, msg)
    except Exception:
        log.exception("인스타 직접 올리기 댓글 처리 중 오류")
    try:
        for msg in fb_comments.run(cfg, rows, build_comment):
            notify.send(cfg, msg)
    except Exception:
        log.exception("페북 자동 댓글 처리 중 오류")


RESTARTS = int(os.environ.get("SNS_RESTARTS", "0"))
STOP = threading.Event()  # 텔레그램 /shutdown


def request_shutdown() -> str:
    STOP.set()
    log.info("텔레그램 /shutdown 요청")
    return f"⏹ 끄는 중이에요 ({PC_LABEL}). 지금 올리는 영상이 있으면 그것까지 끝낸 뒤 꺼지고, 꺼지면 알려드릴게요."
STATE = {"started": datetime.now(), "last_check": None, "last_error": None, "token_checked": None, "token_issues": []}
STATUS_ICON = {"완료": "✅", "일부실패": "⚠️", "처리중": "🔄", "": "⏳"}


def _ago(t: datetime) -> str:
    s = int((datetime.now() - t).total_seconds())
    if s < 60:
        return f"{s}초 전"
    if s < 3600:
        return f"{s // 60}분 전"
    return f"{s // 3600}시간 {s % 3600 // 60}분 전"


def status_text(cfg) -> str:
    up = datetime.now() - STATE["started"]
    lines = [
        "🤖 업로드 봇 상태",
        f"• PC: {PC_LABEL}" + (f" ({HOST})" if PC_LABEL != HOST else ""),
        f"• 켜진 지: {up.days}일 {up.seconds // 3600}시간 {up.seconds % 3600 // 60}분" if up.days else f"• 켜진 지: {up.seconds // 3600}시간 {up.seconds % 3600 // 60}분",
        f"• 마지막 시트 확인: {_ago(STATE['last_check']) if STATE['last_check'] else '아직 없음'}",
    ]
    if RESTARTS:
        lines.append(f"• 자동 복구: {RESTARTS}번 다시 켜짐 (원인은 bot.log)")
    if STATE["last_error"]:
        lines.append(f"• 최근 오류: {STATE['last_error']}")
    if STATE["token_checked"]:
        lines.append(f"• 계정 연결: {'✅ 모두 정상' if not STATE['token_issues'] else '⚠️ 확인 필요'} ({_ago(STATE['token_checked'])} 점검)")
        lines += [f"    - {i}" for i in STATE["token_issues"]]
    pending_yt = len(youtube._load())
    if pending_yt:
        lines.append(f"• 유튜브 댓글 대기: {pending_yt}건 (공개로 바꾸면 자동)")
    pending_ig = ig_manual.count()
    if pending_ig:
        lines.append(f"• 인스타 직접 올리기 대기: {pending_ig}건 (올리면 댓글 자동)")

    _, sheets = owner_services()
    rows = Sheet(sheets, cfg).read()
    cols = cfg["sheet"]["columns"]
    counts = {"완료": 0, "일부실패": 0, "처리중": 0, "": 0}
    for r in rows:
        st = r.values.get(STATUS_COL, "").split("|")[0]
        counts[st if st in counts else ""] += 1
    lines.append(f"• 전체 {len(rows)}건: ✅완료 {counts['완료']} · ⚠️실패 {counts['일부실패']} · 🔄처리중 {counts['처리중']} · ⏳대기 {counts['']}")

    if rows:
        lines.append("\n최근 업로드")
        for r in rows[-5:][::-1]:
            st = r.values.get(STATUS_COL, "").split("|")[0]
            ts = r.values.get("타임스탬프", "")
            acct = r.values.get(cols["account"], "")
            title = (r.values.get(cols["yt_title"], "") or r.values.get(cols["body"], "")).strip().splitlines()
            title = title[0][:20] if title else ""
            lines.append(f"{STATUS_ICON.get(st, '⏳')} {r.number}행 {acct} · {title} ({ts.split(". ", 1)[-1].rsplit(":", 1)[0]})")
            if st == "일부실패":
                bad = [PLATFORM_KO[p] for p, c in RESULT_COLS.items() if r.values.get(c, "").startswith("실패")]
                lines.append(f"    실패: {', '.join(bad)}")
    return "\n".join(lines)


def daily_token_check(cfg) -> None:
    from sns.maintenance import check_tokens

    try:
        STATE["token_issues"] = check_tokens(cfg)
    except Exception as e:
        log.exception("토큰 점검 실패")
        STATE["token_issues"] = [f"점검 중 오류: {str(e)[:100]}"]
    STATE["token_checked"] = datetime.now()
    if STATE["token_issues"]:
        notify.send(cfg, "🔑 계정 연결 점검 — 확인이 필요해요\n" + "\n".join(f"• {i}" for i in STATE["token_issues"]))


def main() -> None:
    global PC_LABEL
    setup_logging()
    cfg = load_config()
    PC_LABEL = pc_label(cfg)
    once = "--once" in sys.argv
    child = "--child" in sys.argv
    # 응답 없는 연결 때문에 영원히 멈추지 않도록 (개별 timeout 이 없는 곳 대비)
    socket.setdefaulttimeout(120)
    if not once and not child:
        from sns import single

        if not single.acquire():
            log.info("이미 실행 중이라 종료합니다")
            return
        # 감시자: 실제 봇을 따로 띄우고, 꺼지거나 멈추면 다시 켬
        watchdog.supervise(cfg, PC_LABEL)
        return
    if not once:
        from sns.telegram_bot import CommandListener, help_text

        watchdog.start(cfg, PC_LABEL)

        from sns.tg_upload import UploadConversation

        def append_row(values: dict) -> None:
            _, sheets = owner_services()
            Sheet(sheets, cfg).append(values)

        CommandListener(
            cfg,
            {"status": lambda: status_text(cfg), "help": help_text, "start": help_text},
            upload=UploadConversation(cfg, append_row),
            shutdown=request_shutdown,
            host=PC_LABEL,
        ).start()
    log.info("업로드 봇 시작 (%s, %s)", PC_LABEL, HOST)
    if not once:
        notify.send(cfg, f"🤖 업로드 봇 시작 ({PC_LABEL})\n상태 확인: /status")
    while True:
        watchdog.beat()
        if not once and (STATE["token_checked"] is None or datetime.now() - STATE["token_checked"] > timedelta(hours=24)):
            daily_token_check(cfg)
        try:
            run_once(cfg)
            if once:
                wait_uploads()
            STATE["last_check"] = datetime.now()
            STATE["last_error"] = None
        except Exception as e:
            log.exception("시트 확인 실패")
            STATE["last_error"] = f"{datetime.now():%H:%M} {str(e)[:150]}"
            notify.send(cfg, f"❗ 업로드 봇 오류: {str(e)[:300]}")
        if once:
            break
        STOP.wait(cfg.get("poll_seconds", 60))
        if STOP.is_set():
            wait_uploads()   # 올리던 줄은 끝까지 (일꾼은 새 줄을 안 잡음)
            log.info("텔레그램 /shutdown 으로 종료합니다")
            notify.send(cfg, f"⏹ 업로드 봇을 껐어요 ({PC_LABEL}). 다시 켜려면 그 PC 에서 start_bot.bat 을 실행하세요.")
            logging.shutdown()
            os._exit(watchdog.SHUTDOWN_EXIT)


if __name__ == "__main__":
    main()
