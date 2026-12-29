"""
auto_sms — 휴대폰과 연결(Phone Link) 앱을 조작해서
  1) 수신 문자를 자동으로 감지해 DB에 저장 (watch_daemon.py가 이 서버로 올려줌)
  2) 상용문구를 골라 원클릭으로 발송
하는 로컬 대시보드.

실행: python app.py  (기본 포트 8060)
watch_daemon.py와 phone_link.py는 pywinauto(Windows 전용)를 쓰므로 이 서버
자체는 아무 OS에서나 뜨지만, 실제 발송(/api/send)과 감시 데몬은 휴대폰
연결 앱이 설치된 윈도우 PC에서만 동작한다.
"""
import os
import secrets
import subprocess
import threading
import time
from datetime import datetime

from flask import Flask, abort, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from db import get_db, get_setting, init_db, make_dedup_key, now_local, set_setting

app = Flask(__name__)
# git pull로 dashboard.html이 바뀌어도 서버 재시작 없이 다음 요청부터 바로
# 반영되게 한다 (기본은 템플릿을 한 번 읽으면 계속 캐시해서 쓴다).
app.config["TEMPLATES_AUTO_RELOAD"] = True
init_db()

# 세션 쿠키에 서명할 때 쓰는 비밀키 — 코드에 박아두면(그리고 깃허브에
# 올라가면) 그 값을 아는 사람이 세션을 위조할 수 있고, 재시작마다 값이
# 바뀌면 다들 로그인이 풀려버린다. 그래서 처음 뜰 때 한 번만 무작위로
# 만들어 settings 테이블(로컬 DB, git에 안 올라감)에 저장해두고 계속
# 재사용한다.
_secret_key = get_setting("flask_secret_key")
if not _secret_key:
    _secret_key = secrets.token_hex(32)
    set_setting("flask_secret_key", _secret_key)
app.secret_key = _secret_key

# phone_link.send_message()는 실제 마우스 클릭/키보드 입력으로 휴대폰과
# 연결 앱 창 하나를 조작한다 - 발송 버튼(api_send)과 업무외 자동발송
# (_dispatch_auto_reply, 별도 스레드)이 동시에 겹치면 같은 창을 두 흐름이
# 같이 건드려서 엉뚱한 대화방에 타이핑되거나 문구가 섞여 나갈 수 있다.
# 이 락으로 실제 발송은 항상 한 번에 하나씩만 진행되게 한다.
_send_lock = threading.Lock()


# ── 로그인 ───────────────────────────────────────────────
# 로그인 화면(및 그 화면이 쓰는 정적 파일)만 예외 — 그 외 모든 페이지/API는
# 로그인해야 접근 가능하다.
_AUTH_EXEMPT_ENDPOINTS = {"login", "static"}

# watch_daemon.py(휴대폰과 연결 앱 화면을 읽어 이 서버로 올리는 별도
# 프로세스)는 브라우저가 아니라 requests 라이브러리로 직접 호출한다 —
# 로그인 세션 쿠키도 없고 Origin/Referer 헤더도 안 보낸다. 그래서 이 두
# 엔드포인트만 로그인/CSRF 검사에서 빼주는데, 대신 아무나 네트워크에서
# 두드릴 수 있으면 안 되니 _is_localhost_request()로 "이 서버 자신"에서
# 온 요청인지 확인한다 — watch_daemon.py는 항상 서버와 같은 PC에서 돈다
# (모듈 상단 설명 참고).
#
# ⚠ api_list_messages(GET /api/messages)는 일부러 여기 안 넣는다 —
# api_save_message/api_heartbeat와 달리 이건 민원 전화번호·본문을 그대로
# 돌려주는 조회 API라서, "로컬 요청이면 로그인 없이 허용"을 그대로
# 적용하면 이 서버가 도는 PC를 로그인 없이 직접 쓸 수 있는 사람 누구나
# URL만으로 전체 민원 내용을 볼 수 있게 되는 구멍이 생긴다. watch_daemon.py의
# _load_recent_seen()이 이 API를 로그인 없이 부르다 401을 받는 건 알고
# 있는 상태 — 실패해도 "재시작 직후 중복 방지 시드가 비어있는" 정도라
# dedup_key UNIQUE 제약이 대부분 커버하므로 당장 치명적이진 않다. 제대로
# 고치려면 watch_daemon.py가 실제 로그인 세션을 흉내내게 해야 하니 별도로
# 다룬다.
_LOCAL_MACHINE_ENDPOINTS = {"api_save_message", "api_heartbeat"}


def _is_localhost_request():
    return request.remote_addr in ("127.0.0.1", "::1")


def _current_user():
    """로그인한 사용자 정보(dict) 또는 None. session.permanent를 안 켜서
    (기본값 False) 브라우저를 닫으면 세션 쿠키가 사라지고 로그아웃된다."""
    uid = session.get("user_id")
    if not uid:
        return None
    conn = get_db()
    row = conn.execute("SELECT id, username, is_admin FROM users WHERE id=?", (uid,)).fetchone()
    conn.close()
    return dict(row) if row else None


# 이 앱은 로그인/세션이 생기면서 상태를 바꾸는(POST/PUT/PATCH/DELETE) 요청마다
# 브라우저가 자동으로 붙여주는 Origin/Referer 헤더가 이 서버 자신인지 확인해서,
# 다른 사이트가 로그인된 브라우저를 통해 몰래 보낸 요청(CSRF)을 걸러낸다 —
# 정상적인 요청은 전부 이 화면 안의 폼/버튼에서 나오므로 Origin이 항상 이
# 서버 자신이다. violation 프로젝트의 같은 검사와 동일한 방식. PUT/PATCH/
# DELETE는 브라우저가 cross-origin으로 보낼 때 CORS preflight에 막히긴
# 하지만(이 서버는 CORS 허용 헤더를 안 보냄), 그건 이 서버가 의도한 방어가
# 아니라 "어쩌다 막힌" 것이라 명시적으로 같이 검사한다.
_STATE_CHANGING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


@app.before_request
def _verify_same_origin():
    if request.method not in _STATE_CHANGING_METHODS or request.endpoint in _LOCAL_MACHINE_ENDPOINTS:
        return
    expected = request.host_url.rstrip("/")
    origin = request.headers.get("Origin")
    if origin is not None:
        if origin.rstrip("/") != expected:
            abort(403)
        return
    referer = request.headers.get("Referer")
    if referer is not None and (referer == expected or referer.startswith(expected + "/")):
        return
    abort(403)


@app.before_request
def _require_login():
    if request.endpoint is None or request.endpoint in _AUTH_EXEMPT_ENDPOINTS:
        return
    if request.endpoint in _LOCAL_MACHINE_ENDPOINTS and _is_localhost_request():
        return
    if _current_user():
        return
    # /api/*는 대시보드의 JS fetch가 부르므로, 로그인 화면으로 리다이렉트해봐야
    # JS가 그 HTML을 JSON으로 파싱하려다 에러만 난다 — 401을 그대로 돌려준다.
    if request.path.startswith("/api/"):
        return jsonify({"error": "로그인이 필요합니다"}), 401
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    """아직 계정이 하나도 없으면(처음 실행) 관리자 계정을 직접 만드는
    화면으로, 그 뒤로는 평범한 로그인 화면으로 동작한다 — 기본 비밀번호를
    코드에 박아두지 않기 위해서다."""
    conn = get_db()
    first_run = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    error = None

    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        if first_run:
            if not username or len(password) < 4:
                error = "아이디를 입력하고, 비밀번호는 4자 이상으로 정해주세요."
            else:
                cur = conn.execute(
                    "INSERT INTO users (username, password_hash, is_admin) VALUES (?,?,1)",
                    (username, generate_password_hash(password)),
                )
                conn.commit()
                session["user_id"] = cur.lastrowid
                conn.close()
                return redirect(url_for("index"))
        else:
            row = conn.execute(
                "SELECT id, password_hash FROM users WHERE username=?", (username,)
            ).fetchone()
            if row and check_password_hash(row["password_hash"], password):
                session["user_id"] = row["id"]
                conn.close()
                return redirect(url_for("index"))
            error = "아이디 또는 비밀번호가 올바르지 않습니다."

    conn.close()
    return render_template("login.html", first_run=first_run, error=error)


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/api/users", methods=["GET"])
def api_list_users():
    user = _current_user()
    if not user["is_admin"]:
        return jsonify({"error": "관리자만 볼 수 있습니다"}), 403
    conn = get_db()
    rows = conn.execute("SELECT id, username, is_admin, created_at FROM users ORDER BY id").fetchall()
    conn.close()
    return jsonify({"users": [dict(r) for r in rows]})


@app.route("/api/users", methods=["POST"])
def api_create_user():
    user = _current_user()
    if not user["is_admin"]:
        return jsonify({"error": "관리자만 계정을 추가할 수 있습니다"}), 403
    data = request.get_json(force=True, silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    if not username or len(password) < 4:
        return jsonify({"error": "아이디를 입력하고, 비밀번호는 4자 이상으로 정해주세요."}), 400
    conn = get_db()
    if conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
        conn.close()
        return jsonify({"error": "이미 있는 아이디입니다"}), 400
    conn.execute(
        "INSERT INTO users (username, password_hash, is_admin) VALUES (?,?,?)",
        (username, generate_password_hash(password), 1 if data.get("is_admin") else 0),
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/users/<int:user_id>/reset_password", methods=["POST"])
def api_reset_password(user_id):
    """비밀번호를 잊어버린 팀원을 위해, 관리자가 새 비밀번호를 대신
    정해준다 - 이메일 등으로 본인 확인 후 재설정 링크를 보내는 절차는
    이 규모(팀 3명, 관리자가 서로 다 아는 사이)에 비해 과하다고 보고,
    "관리자가 계정을 관리한다"는 기존 방식을 그대로 확장했다."""
    user = _current_user()
    if not user["is_admin"]:
        return jsonify({"error": "관리자만 비밀번호를 초기화할 수 있습니다"}), 403
    data = request.get_json(force=True, silent=True) or {}
    password = data.get("password") or ""
    if len(password) < 4:
        return jsonify({"error": "비밀번호는 4자 이상으로 정해주세요."}), 400
    conn = get_db()
    if not conn.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone():
        conn.close()
        return jsonify({"error": "존재하지 않는 계정입니다"}), 404
    conn.execute(
        "UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(password), user_id)
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


# ── 대시보드 화면 ────────────────────────────────────────
@app.route("/")
def index():
    return render_template("dashboard.html", current_user=_current_user())


def _build_threads(rows: list) -> list:
    """민원(수신 문자) 한 건에 답신(발신 문자)이 여러 개 이어질 수 있어서,
    평평한 메시지 목록을 "민원 + 그 이후 답신들" 스레드 단위로 묶는다.

    thread_id가 찍혀 있는 메시지들은 그 값이 같은 것끼리 무조건 한
    스레드로 묶는다 — 체크박스로 수동 병합된 것(api_merge_threads() 참고)
    뿐 아니라, 화면의 "문자발송"으로 보낸 답신도 그 답신이 어느 민원 밑
    send-box에서 나갔는지(complaint_id, api_send() 참고)에 따라 그 민원의
    thread_id로 명시적으로 묶인다. 같은 번호로 서로 다른 민원이 따로 와
    있을 수 있어서, 번호만 보고 "그 민원보다 나중에 온 발신 문자는 다
    답신"으로 넘겨짚으면 오래된 민원에 대한 답신이 그 번호의 최신 민원
    스레드로 잘못 붙어버린다 — 그래서 thread_id 없이 들어오는 발신
    문자(예: 업무외 자동발송, watch_daemon이 감지한 옛 데이터)에 한해서만
    아래의 시간 순서 규칙(같은 번호로 그 민원보다 나중에 온 발신 문자를
    답신으로 간주)으로 보조적으로 묶는다.

    번호에 아직 수신 문자가 없는데 발신 문자가 먼저 있는 경우(과거 데이터 등)는
    그 발신 문자 자체를 스레드의 머리글로 두고 답신 컨트롤 없이 보여준다.

    limit으로 잘린 목록 범위 안에서만 묶으므로, 아주 오래된 민원의 답신이
    지금 화면에 안 보이는 범위에 있으면 별도 스레드로 갈라져 보일 수 있다 —
    "최근 메시지" 목록이 최근 활동을 보여주는 용도라 실용적으로 충분하다고
    보고, 정확성을 위해 전체 이력을 따로 조회하지는 않는다."""
    rows_asc = sorted(rows, key=lambda r: r["id"])
    threads_by_manual_id = {}
    open_thread_by_phone = {}
    threads = []
    for r in rows_asc:
        manual_tid = r.get("thread_id")
        if manual_tid:
            thread = threads_by_manual_id.get(manual_tid)
            if thread is None:
                thread = {"complaint": r, "replies": []}
                threads_by_manual_id[manual_tid] = thread
                threads.append(thread)
            else:
                thread["replies"].append(r)
            continue
        phone = r["phone_number"]
        if r["direction"] == "in":
            thread = {"complaint": r, "replies": []}
            threads.append(thread)
            open_thread_by_phone[phone] = thread
        else:
            thread = open_thread_by_phone.get(phone)
            if thread is None:
                thread = {"complaint": r, "replies": []}
                threads.append(thread)
                open_thread_by_phone[phone] = thread
            else:
                thread["replies"].append(r)
    threads.reverse()
    return threads


# ── 수신 메시지 ──────────────────────────────────────────
@app.route("/api/messages", methods=["GET"])
def api_list_messages():
    """메시지 목록. phone을 주면 그 번호와의 대화만 반환한다.

    since를 주면(YYYY-MM-DD) 그 날짜 00:00 이후에 저장된 것만, until을
    주면(YYYY-MM-DD) 그 날짜 23:59:59 이전에 저장된 것만 돌려준다 —
    화면의 기간 선택(오늘/이번 주/이번 달/전체/직접 선택)이 쓰는 값이다.
    직접 선택(커스텀 범위)만 since·until을 같이 보내고, 나머지 프리셋은
    since만(전체는 둘 다 안 보냄) 보낸다. 예전에는 limit=100으로만
    잘라서, 몇 달 쌓이면 지난달 민원은 목록에도 검색에도 아예 안 나오는
    문제가 있었다(검색·페이지네이션이 전부 받아온 100건 안에서만 도는
    구조라서). 이제 기간으로 끊어서 그 안은 전부 내려주고, limit은 한
    번에 너무 많이 실어보내지 않기 위한 상한으로만 남긴다.

    ⚠ 기간을 좁히면 _build_threads()가 볼 수 있는 범위도 같이 좁아진다 —
    답신이 기간 안에 있는데 그 답신이 달린 민원이 기간 밖이면 답신만 따로
    떨어진 스레드로 보인다(thread_id로 묶인 것은 영향 없음). 원래 limit
    방식에도 있던 한계고, 기간을 넓히면 자연히 해소되므로 그대로 둔다."""
    limit = request.args.get("limit", 2000, type=int)
    phone = request.args.get("phone", "").strip()
    since = request.args.get("since", "").strip()
    until = request.args.get("until", "").strip()

    where = []
    params = []
    if phone:
        where.append("phone_number=?")
        params.append(phone)
    if since:
        where.append("created_at >= ?")
        params.append(f"{since} 00:00:00")
    if until:
        where.append("created_at <= ?")
        params.append(f"{until} 23:59:59")
    sql = "SELECT * FROM messages"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)

    conn = get_db()
    rows = conn.execute(sql, params).fetchall()
    conn.close()
    return jsonify({"threads": _build_threads([dict(r) for r in rows])})


# 업무외 자동발송이 "업무시간"으로 볼 범위 — 평일 09:00~18:00. 필요하면 이
# 상수만 바꾸면 된다(화면에는 아직 별도 설정 UI가 없음).
BUSINESS_START_HOUR = 9
BUSINESS_END_HOUR = 18

# 나눠 보낸 문자처럼 같은 번호에서 짧은 시간 안에 여러 통이 연달아 올 때,
# 매 통마다 자동발송이 또 나가면 스팸처럼 느껴진다 — 그 번호로 이 시간(분)
# 안에 이미 발신 문자가 나갔으면 자동발송을 건너뛴다. auto_reply_enabled와
# 같은 방식(settings 테이블)으로 화면에서 바로 바꿀 수 있게 뒀다 - 저장된
# 적이 없으면(처음 실행) 이 기본값을 쓴다.
AUTO_REPLY_QUIET_MINUTES_DEFAULT = "1"


def _is_business_hours(now: datetime = None) -> bool:
    now = now or datetime.now()
    if now.weekday() >= 5:  # 5=토요일, 6=일요일
        return False
    return BUSINESS_START_HOUR <= now.hour < BUSINESS_END_HOUR


def _dispatch_auto_reply(phone_number: str, complaint_id: int):
    """_maybe_send_auto_reply()를 별도 스레드에서 실행한다.

    phone_link.send_message()는 창을 찾고 열고 타이핑하고 보내기 버튼을
    누르는 여러 단계를 거치는 실제 UI 자동화라 몇 초에서 길게는 그 이상
    걸릴 수 있다. 이 서버(app.run())는 threaded=False라 요청을 한 번에
    하나씩만 처리하는데, 이 호출을 요청 처리 스레드에서 그대로 기다리면
    — (1) watch_daemon.py 쪽 요청이 10초 타임아웃에 걸려 "전송 실패"로
    잘못 보이고(실제로는 수신 문자 저장 자체는 이미 끝난 뒤라 성공한
    경우가 많음), (2) 더 심각하게는 그 사이 들어오는 다른 요청들(새 수신
    문자 저장, 대시보드 조회 등)이 전부 그 뒤에 밀려서, 자동발송이 오래
    걸리거나 멈춰버리면 그동안 새 문자가 실제로 DB에 저장되지 않는
    것처럼 보이는 문제로 이어진다. 그래서 자동발송은 응답을 기다리지
    않고 별도 스레드로 넘겨서, 수신 문자 저장 응답은 항상 즉시 돌아가고
    서버도 그 사이 다른 요청을 계속 받을 수 있게 한다.

    complaint_id는 이 자동발송을 유발한 "그 민원"의 id다 — 이게 몇 초
    걸리는 사이 같은 번호로 또 다른(별개) 민원이 들어오면, 그 새 민원이
    _build_threads()의 "이 번호의 현재 열린 스레드" 포인터를 앞질러
    바꿔버린다. complaint_id 없이 phone_number만으로 답신을 저장하면
    _build_threads()가 그 시점에 "가장 최근" 스레드에 무조건 붙여버려서,
    먼저 들어온 민원에 대한 자동발송이 나중에 들어온 민원 밑으로 잘못
    붙는 사고로 이어진다(실제로 확인됨 — api_send()의 같은 문제를
    complaint_id로 이미 고쳐뒀던 것과 동일한 원인).

    ⚠ 이 스레드는 Flask 요청 스레드가 아니라 새로 뜨는 스레드라, 그
    안에서 pywinauto(UI Automation)를 처음 쓰는 거면 윈도우에서 그
    스레드용으로 COM을 따로 초기화해줘야 한다(스레드마다 필요, 메인
    스레드에서 됐다고 다른 스레드까지 적용되는 게 아님). pythoncom도
    윈도우 전용이라 phone_link처럼 지연 import하고, 실패하면(리눅스 등)
    그냥 건너뛴다."""
    def run():
        com_initialized = False
        try:
            import pythoncom
            pythoncom.CoInitializeEx(pythoncom.COINIT_MULTITHREADED)
            com_initialized = True
        except Exception:
            pass
        try:
            _maybe_send_auto_reply(phone_number, complaint_id)
        except Exception as e:
            print(f"[업무외 자동발송] 예상 못한 오류 ({phone_number}): {e!r}")
        finally:
            if com_initialized:
                import pythoncom
                pythoncom.CoUninitialize()

    threading.Thread(target=run, daemon=True).start()


def _maybe_send_auto_reply(phone_number: str, complaint_id: int):
    """"업무외 자동발송" 토글이 켜져 있으면 화면에서 골라둔 상용문구를 그
    번호로 자동 발송한다. 평일 업무시간(_is_business_hours())엔 여기서
    막지 않는다 — 공휴일처럼 요일상 평일이지만 실제로는 아무도 없는
    날에도 직원이 퇴근 전 토글만 켜두면 자동발송이 되어야 하기 때문이다
    (요일만으로 공휴일을 자동 판별할 수는 없어서, 그 판단을 직원이 토글로
    직접 하도록 뒤집은 것). 즉 토글은 껐다 켜기 전까지 계속 유지되고,
    "업무시간이면 자동 대기"하는 동작은 더 이상 없다 — 출근하면 직접
    꺼야 한다."""
    conn = get_db()
    try:
        if get_setting("auto_reply_enabled", "0") != "1":
            return
        template_id = get_setting("auto_reply_template_id", "")
        if not template_id:
            return
        template = conn.execute(
            "SELECT body FROM templates WHERE id=?", (template_id,)
        ).fetchone()
        if not template:
            return
        try:
            quiet_minutes = int(get_setting("auto_reply_quiet_minutes", AUTO_REPLY_QUIET_MINUTES_DEFAULT))
        except (TypeError, ValueError):
            quiet_minutes = int(AUTO_REPLY_QUIET_MINUTES_DEFAULT)
        recent_out = conn.execute(
            "SELECT 1 FROM messages WHERE phone_number=? AND direction='out' "
            f"AND created_at >= datetime('now','localtime','-{quiet_minutes} minutes') LIMIT 1",
            (phone_number,),
        ).fetchone()
        if recent_out:
            return
        body = template["body"]
        # api_send()와 같은 규칙 — 이 민원이 아직 한 번도 병합/앵커된 적
        # 없으면 자기 자신의 id를 thread_id로 삼아 스스로를 앵커로 만든다.
        # 이렇게 명시적으로 묶어두면, 발송이 진행되는 몇 초 사이 같은
        # 번호로 다른 민원이 새로 들어와도(_build_threads()의 "현재 열린
        # 스레드" 포인터가 그쪽으로 옮겨가도) 이 자동발송은 항상 자신을
        # 유발한 민원 밑에 정확히 붙는다.
        row = conn.execute("SELECT thread_id FROM messages WHERE id=?", (complaint_id,)).fetchone()
        thread_id = (row["thread_id"] or complaint_id) if row else None
        if row and row["thread_id"] is None:
            conn.execute("UPDATE messages SET thread_id=? WHERE id=?", (thread_id, complaint_id))
            conn.commit()
    finally:
        conn.close()

    # phone_link.send_message()는 창을 열고 타이핑하고 보내기까지 여러 단계를
    # 거치는 실제 UI 자동화라 몇 초씩 걸릴 수 있고, 그 사이 use_reloader가
    # git pull로 바뀐 파일을 감지해 프로세스를 재시작하는 것과 타이밍이
    # 겹치면 발송 직후 코드가 아예 실행되다 만 채로 끊길 수 있다. 그래서
    # "문자는 실제로 나갔는데 기록만 안 남는" 사고를 최대한 줄이려고, DB
    # 기록을 발송 "전에" 먼저 남겨두고(발송에 실패한 경우에만 되돌린다) —
    # 반대 순서(발송 후 기록)로 하면 발송은 됐는데 기록이 아예 안 남는
    # 쪽으로 실패하기 쉽고, 그 경우는 원인도 알기 어렵다.
    conn = get_db()
    cur = conn.execute(
        "INSERT INTO messages (phone_number, body, direction, dedup_key, created_at, auto_sent, thread_id) "
        "VALUES (?,?,'out',NULL,?,1,?)",
        (phone_number, body, now_local(), thread_id),
    )
    row_id = cur.lastrowid
    conn.commit()
    conn.close()

    try:
        import phone_link
        with _send_lock:
            phone_link.send_message(phone_number, body)
    except Exception as e:
        print(f"[업무외 자동발송] 발송 실패, 기록도 되돌립니다 ({phone_number}): {e!r}")
        conn = get_db()
        conn.execute("DELETE FROM messages WHERE id=?", (row_id,))
        conn.commit()
        conn.close()


@app.route("/api/messages", methods=["POST"])
def api_save_message():
    """watch_daemon.py가 새 수신 문자를 감지했을 때 호출하는 엔드포인트.
    같은 메시지가 여러 번 감지돼도(화면을 반복해서 훑으므로 흔함) dedup_key
    UNIQUE 제약으로 한 번만 저장된다 — INSERT OR IGNORE라 중복이어도 에러가
    아니라 조용히 무시되고, 그 여부를 inserted로 알려준다."""
    data = request.get_json(force=True, silent=True) or {}
    phone_number = (data.get("phone_number") or "").strip()
    body = (data.get("body") or "").strip()
    msg_time = (data.get("msg_time") or "").strip()
    contact_name = (data.get("contact_name") or "").strip()
    if not phone_number or not body:
        return jsonify({"error": "phone_number와 body는 필수입니다"}), 400

    conn = get_db()
    # 알림 패널 파싱(phone_link.py)이 우리가 보낸 답신을 수신 문자로 잘못
    # 잡아내는 경우에 대한 안전망 — 알림 카드 안에서 "나"가 보낸 구간을
    # UI 구조만으로 완벽하게 구분하기 어려워서(실제로 그 판단 로직이
    # 오히려 진짜 수신 문자를 놓치는 사고로 이어진 적도 있음), 여기서는
    # 같은 번호로 우리가 최근에 정확히 같은 문구를 보낸 적이 있는지를
    # 서버 쪽 실제 발신 기록으로 한 번 더 확인한다 — 있으면 우리 답신이
    # 알림에 다시 잡힌 것으로 보고 수신 문자로 저장하지 않는다.
    #
    # 이 오탐은 보통 답신을 보낸 직후 다음 폴링 한두 번 안에 일어나므로,
    # 그 시점만 가려낼 만큼만 창을 짧게 잡는다 — 예전엔 하루로 넉넉히
    # 잡았었는데, 그러면 민원인이 우리가 최근에 보낸 것과 우연히 똑같은
    # 짧은 문구(예: "네", "확인했습니다")를 하루 안에 보내기만 해도 진짜
    # 수신 문자가 조용히 버려지는 부작용이 있었다. 5분이면 이 오탐이
    # 실제로 일어나는 시점은 충분히 덮으면서, 그런 부작용은 크게 줄어든다.
    self_echo = conn.execute(
        "SELECT 1 FROM messages WHERE phone_number=? AND direction='out' AND body=? "
        "AND created_at >= datetime('now','localtime','-5 minutes') LIMIT 1",
        (phone_number, body),
    ).fetchone()
    if self_echo:
        conn.close()
        print(f"[self-echo] {phone_number}에게 보낸 것과 같은 문구라 수신 저장을 건너뜁니다: {body[:30]!r}")
        return jsonify({"ok": True, "inserted": False, "skipped_self_echo": True})

    dedup_key = make_dedup_key(phone_number, body, msg_time)
    cur = conn.execute(
        "INSERT OR IGNORE INTO messages (phone_number, contact_name, body, direction, msg_time, dedup_key, created_at) "
        "VALUES (?,?,?,'in',?,?,?)",
        (phone_number, contact_name, body, msg_time, dedup_key, now_local()),
    )
    inserted = cur.rowcount > 0
    complaint_id = cur.lastrowid
    conn.commit()
    conn.close()
    if inserted:
        # 별도 스레드로 넘겨서 자동발송(느릴 수 있는 UI 자동화)이 끝나길
        # 기다리지 않고 바로 응답한다 — 이유는 _dispatch_auto_reply() 설명
        # 참고. 스레드 안에서 나는 예외는 거기서 이미 잡아서 로그만 남기므로
        # 여기서 또 감쌀 필요는 없다. complaint_id를 같이 넘기는 이유는
        # _dispatch_auto_reply() 설명 참고 — 이 민원에 명시적으로 스레드를
        # 묶기 위해서다.
        _dispatch_auto_reply(phone_number, complaint_id)
    return jsonify({"ok": True, "inserted": inserted})


@app.route("/api/messages/<int:mid>/status", methods=["PATCH"])
def api_update_message_status(mid):
    data = request.get_json(force=True, silent=True) or {}
    status = (data.get("status") or "").strip()
    conn = get_db()
    conn.execute("UPDATE messages SET status=? WHERE id=?", (status, mid))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/messages/<int:msg_id>", methods=["PUT"])
def api_update_message(msg_id):
    """민원 문자 목록에서 직원이 직접 채워 넣는 입력/접수번호를 저장한다.
    둘 다 자유 텍스트라 값 검증은 안 하고, 빈 문자열로 지우는 것도 그대로
    허용한다. 화면(dashboard.js)이 한 칸만 바뀌어도 그 행의 두 값을 항상
    같이 보내므로, 여기서도 두 컬럼을 한 번에 덮어쓴다 — 하나만 받으면
    나머지 한 칸이 빈 값으로 덮어써질 위험이 있어 일부러 이렇게 맞췄다.
    처리상태(status)는 이 라우트가 아니라 위의 PATCH .../status 전용
    엔드포인트로 따로 관리한다."""
    data = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    if not conn.execute("SELECT 1 FROM messages WHERE id=?", (msg_id,)).fetchone():
        conn.close()
        return jsonify({"error": "메시지를 찾을 수 없습니다"}), 404
    conn.execute(
        "UPDATE messages SET manual_input=?, receipt_no=? WHERE id=?",
        (
            (data.get("manual_input") or "").strip(),
            (data.get("receipt_no") or "").strip(),
            msg_id,
        ),
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/messages/delete", methods=["POST"])
def api_delete_messages():
    """체크박스로 고른 민원 스레드를 삭제한다. 화면(dashboard.js)이 선택된
    민원의 id뿐 아니라 그 밑에 달린 답신들의 id까지 전부 모아서 보내므로,
    여기서는 받은 id들을 그대로 지우기만 한다 — 되돌릴 수 없는 작업이라
    확인창은 프론트에서 이미 한 번 거쳤다."""
    data = request.get_json(force=True, silent=True) or {}
    raw_ids = data.get("ids") or []
    ids = []
    for i in raw_ids:
        try:
            ids.append(int(i))
        except (TypeError, ValueError):
            pass
    if not ids:
        return jsonify({"error": "ids가 필요합니다"}), 400
    conn = get_db()
    placeholders = ",".join("?" * len(ids))
    cur = conn.execute(f"DELETE FROM messages WHERE id IN ({placeholders})", ids)
    deleted = cur.rowcount
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "deleted": deleted})


@app.route("/api/threads/merge", methods=["POST"])
def api_merge_threads():
    """같은 민원인이 시간차를 두고 다시 보내서 스레드가 갈라진 경우를 위한
    기능 — 화면에서 체크박스로 고른 여러 스레드(각각의 민원 id로 식별)를
    한 스레드로 합친다. 각 스레드에 이미 딸려 있는 답신들까지 포함해서
    관련된 모든 메시지에 같은 thread_id를 매기면, 다음 조회부터
    _build_threads()가 그 값으로 하나로 묶어서 보여준다.

    thread_id는 합쳐지는 메시지들 중 가장 작은(가장 오래된) id를 그대로
    쓴다 — 이미 한 번 병합된 스레드를 다른 스레드와 또 합치는 경우에도
    _build_threads()가 기존 thread_id를 우선하므로 자동으로 같이 딸려온다."""
    data = request.get_json(force=True, silent=True) or {}
    complaint_ids = data.get("complaint_ids") or []
    if not isinstance(complaint_ids, list) or len(complaint_ids) < 2:
        return jsonify({"error": "병합하려면 스레드를 2개 이상 선택하세요"}), 400

    conn = get_db()
    rows = conn.execute("SELECT * FROM messages ORDER BY id").fetchall()
    threads = _build_threads([dict(r) for r in rows])

    target_ids = set()
    for t in threads:
        if t["complaint"]["id"] in complaint_ids:
            target_ids.add(t["complaint"]["id"])
            target_ids.update(rp["id"] for rp in t["replies"])
    if not target_ids:
        conn.close()
        return jsonify({"error": "선택한 스레드를 찾을 수 없습니다"}), 404

    new_thread_id = min(target_ids)
    conn.executemany(
        "UPDATE messages SET thread_id=? WHERE id=?",
        [(new_thread_id, mid) for mid in target_ids],
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "thread_id": new_thread_id})


# ── 상용문구 ─────────────────────────────────────────────
@app.route("/api/templates", methods=["GET"])
def api_list_templates():
    conn = get_db()
    rows = conn.execute("SELECT * FROM templates ORDER BY sort_no, id").fetchall()
    conn.close()
    return jsonify({"templates": [dict(r) for r in rows]})


@app.route("/api/templates", methods=["POST"])
def api_add_template():
    data = request.get_json(force=True, silent=True) or {}
    title = (data.get("title") or "").strip()
    body = (data.get("body") or "").strip()
    if not title or not body:
        return jsonify({"error": "제목과 내용을 입력하세요"}), 400
    conn = get_db()
    conn.execute(
        "INSERT INTO templates (title, body, sort_no) VALUES (?,?,?)",
        (title, body, int(data.get("sort_no", 0))),
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/templates/<int:tid>", methods=["PUT"])
def api_update_template(tid):
    data = request.get_json(force=True, silent=True) or {}
    title = (data.get("title") or "").strip()
    body = (data.get("body") or "").strip()
    if not title or not body:
        return jsonify({"error": "제목과 내용을 입력하세요"}), 400
    conn = get_db()
    conn.execute(
        "UPDATE templates SET title=?, body=?, sort_no=? WHERE id=?",
        (title, body, int(data.get("sort_no", 0)), tid),
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.route("/api/templates/<int:tid>", methods=["DELETE"])
def api_delete_template(tid):
    conn = get_db()
    conn.execute("DELETE FROM templates WHERE id=?", (tid,))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


# ── 감시 데몬 상태 (heartbeat) ──────────────────────────────
# watch_daemon.py가 이 초 간격(--interval 기본 5초)보다 훨씬 오래
# heartbeat를 안 보내면 감시가 멈춘 걸로 본다. 폴링 한두 번 놓치는 정도는
# 화면을 읽다 느려진 것일 수 있어서 넉넉하게 잡는다.
WATCHER_STALE_SECONDS = 60
# 휴대폰과 연결 앱의 "마지막 업데이트"가 이 분 수 이상 지났으면 폰과의 동기화가
# 멈춘 것으로 본다.
PHONE_SYNC_STALE_MINUTES = 10


def _maybe_auto_disable_reply():
    """auto_reply_until에 해제 예정 시각이 저장돼 있고 이미 지났으면
    자동발송을 꺼준다. 새 민원이 안 들어와도 지정 시각에 맞춰 꺼져야
    하므로, 특정 이벤트(수신 저장 등)가 아니라 watch_daemon.py가 몇 초
    간격으로 계속 호출하는 heartbeat와 대시보드가 주기적으로 부르는
    상태/설정 조회, 이 세 군데에서 매번 불러서 체크한다."""
    if get_setting("auto_reply_enabled", "0") != "1":
        return
    until = get_setting("auto_reply_until", "")
    if not until:
        return
    try:
        until_dt = datetime.strptime(until, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return
    if datetime.now() >= until_dt:
        set_setting("auto_reply_enabled", "0")
        set_setting("auto_reply_until", "")
        print(f"[업무외 자동발송] 설정된 해제 일시({until})가 지나 자동으로 꺼졌습니다")


@app.route("/api/heartbeat", methods=["POST"])
def api_heartbeat():
    """watch_daemon.py가 매 폴링 주기마다 호출한다 — 자세한 이유는
    watch_daemon.make_heartbeat() 참고. 마지막 시각과 그 주기가 정상
    폴링이었는지를 settings에 남겨두고, 대시보드가 /api/status로 읽어간다."""
    data = request.get_json(force=True, silent=True) or {}
    set_setting("watcher_last_seen", now_local())
    set_setting("watcher_last_ok", "1" if data.get("polled_ok") else "0")
    link = data.get("link") or {}
    connected = link.get("connected")
    set_setting("phone_connected", "" if connected is None else ("1" if connected else "0"))
    set_setting("phone_link_text", str(link.get("text") or "")[:100])
    refresh = link.get("refresh_minutes")
    set_setting("phone_refresh_minutes", str(refresh) if isinstance(refresh, int) else "")
    _maybe_auto_disable_reply()
    return jsonify({"ok": True})


@app.route("/api/status", methods=["GET"])
def api_status():
    """대시보드 상단에 띄울 운영 상태 — 감시 데몬이 살아있는지, 지금이
    업무시간인지, 자동발송이 켜져 있는지. 대시보드는 이 셋을 조합해서
    "감시 중단됨" 배너나 "업무시간인데 자동발송 켜짐" 경고를 띄운다."""
    _maybe_auto_disable_reply()
    last_seen = get_setting("watcher_last_seen", "")
    seconds_ago = None
    if last_seen:
        try:
            seconds_ago = int((datetime.now() - datetime.strptime(last_seen, "%Y-%m-%d %H:%M:%S")).total_seconds())
        except ValueError:
            seconds_ago = None
    # heartbeat를 한 번도 받은 적 없으면(seconds_ago가 None) 감시가 도는지
    # 알 수 없는 상태다 — "정상"으로 단정하지 않고 alive=False로 둬서
    # 화면이 확인을 요구하게 한다.
    alive = seconds_ago is not None and seconds_ago <= WATCHER_STALE_SECONDS
    # 폰 연결 상태: 연결 버튼이 "연결됨"이 아니거나, 마지막 동기화가 오래됐으면
    # 문자가 안 들어오고 있을 수 있다. 값을 못 읽은 경우(None)는 문제로 단정하지 않는다.
    connected_raw = get_setting("phone_connected", "")
    refresh_raw = get_setting("phone_refresh_minutes", "")
    refresh_minutes = int(refresh_raw) if refresh_raw.isdigit() else None
    phone_disconnected = connected_raw == "0"
    phone_sync_stale = refresh_minutes is not None and refresh_minutes >= PHONE_SYNC_STALE_MINUTES
    return jsonify({
        "phone": {
            "connected": None if connected_raw == "" else connected_raw == "1",
            "text": get_setting("phone_link_text", ""),
            "refresh_minutes": refresh_minutes,
            "problem": phone_disconnected or phone_sync_stale,
            "sync_stale": phone_sync_stale,
        },
        "watcher": {
            "alive": alive,
            "polling_ok": get_setting("watcher_last_ok", "0") == "1",
            "last_seen": last_seen,
            "seconds_ago": seconds_ago,
        },
        "business_hours_now": _is_business_hours(),
        "auto_reply_enabled": get_setting("auto_reply_enabled", "0") == "1",
    })


# ── 업무외 자동발송 설정 ────────────────────────────────────
@app.route("/api/settings/auto_reply", methods=["GET"])
def api_get_auto_reply_settings():
    _maybe_auto_disable_reply()
    template_id = get_setting("auto_reply_template_id", "")
    return jsonify({
        "enabled": get_setting("auto_reply_enabled", "0") == "1",
        "template_id": int(template_id) if template_id else None,
        "quiet_minutes": int(get_setting("auto_reply_quiet_minutes", AUTO_REPLY_QUIET_MINUTES_DEFAULT)),
        "until": get_setting("auto_reply_until", ""),
        "business_hours_now": _is_business_hours(),
    })


@app.route("/api/settings/auto_reply", methods=["PUT"])
def api_update_auto_reply_settings():
    data = request.get_json(force=True, silent=True) or {}
    enabled = bool(data.get("enabled"))
    set_setting("auto_reply_enabled", "1" if enabled else "0")
    template_id = data.get("template_id")
    set_setting("auto_reply_template_id", str(template_id) if template_id else "")
    quiet_minutes = data.get("quiet_minutes")
    try:
        quiet_minutes = int(quiet_minutes)
        if quiet_minutes < 0:
            raise ValueError
    except (TypeError, ValueError):
        quiet_minutes = int(AUTO_REPLY_QUIET_MINUTES_DEFAULT)
    set_setting("auto_reply_quiet_minutes", str(quiet_minutes))

    # 해제 일시: 켜져 있고 값이 넘어왔을 때만 저장한다. 껐거나(수동/자동)
    # 값을 비워서 보내면(계속 켜두고 싶은 경우) 예약을 지운다 — 그래야
    # 다음에 다시 켤 때 지난번 지나버린 해제 시각이 남아있다가 켜자마자
    # 바로 꺼지는 사고를 막는다.
    until_raw = (data.get("until") or "").strip().replace("T", " ")
    if enabled and until_raw:
        if len(until_raw) == 16:  # datetime-local이 초 없이 "YYYY-MM-DD HH:MM"만 줌
            until_raw += ":00"
        try:
            datetime.strptime(until_raw, "%Y-%m-%d %H:%M:%S")
            set_setting("auto_reply_until", until_raw)
        except ValueError:
            set_setting("auto_reply_until", "")
    else:
        set_setting("auto_reply_until", "")
    return jsonify({"ok": True})


# ── 발송 ─────────────────────────────────────────────────
@app.route("/api/send", methods=["POST"])
def api_send():
    """대시보드의 '발송' 버튼 → 휴대폰과 연결 앱을 pywinauto로 조작해 실제
    문자를 보낸다. pywinauto는 윈도우 전용이라 여기서 지연 import한다 —
    그래야 리눅스/개발 환경에서도 서버 자체(메시지 목록, 상용문구 관리)는
    문제없이 뜨고, 실제 발송을 시도할 때만 이 라우트에서 에러가 난다."""
    data = request.get_json(force=True, silent=True) or {}
    phone_number = (data.get("phone_number") or "").strip()
    body = (data.get("body") or "").strip()
    complaint_id = data.get("complaint_id")
    if not phone_number or not body:
        return jsonify({"error": "수신번호와 문구를 입력하세요"}), 400

    try:
        import phone_link
    except Exception as e:
        return jsonify({"error": f"phone_link 모듈을 불러오지 못했습니다 (윈도우 전용 기능입니다): {e}"}), 500

    try:
        with _send_lock:
            phone_link.send_message(phone_number, body)
    except Exception as e:
        return jsonify({"error": f"발송 실패: {e}"}), 502

    conn = get_db()
    # 같은 번호로 서로 다른 민원이 따로 들어와 있을 수 있다 — thread_id 없이
    # phone_number만으로 저장하면 _build_threads()가 그 번호의 "가장 최근"
    # 수신 스레드에 무조건 붙여버려서, 예전 민원 화면에서 답신을 보내도
    # 최신 민원 스레드로 잘못 들어가 버린다. 그래서 화면이 어떤 민원(스레드)
    # 밑에서 보낸 답신인지(complaint_id)를 같이 보내주면, 그 스레드에
    # 명시적으로 묶는다 — 그 민원이 아직 한 번도 병합된 적 없어 thread_id가
    # 비어 있으면(api_merge_threads와 같은 규칙으로) 자기 자신의 id를
    # thread_id로 삼아 스스로를 앵커로 만든다.
    thread_id = None
    if complaint_id:
        row = conn.execute("SELECT thread_id FROM messages WHERE id=?", (complaint_id,)).fetchone()
        if row:
            thread_id = row["thread_id"] or complaint_id
            if row["thread_id"] is None:
                conn.execute("UPDATE messages SET thread_id=? WHERE id=?", (thread_id, complaint_id))
    # dedup_key는 워처가 같은 수신 문자를 중복 저장하지 않게 막는 용도라 발신
    # 기록에는 필요 없다 — NULL로 두면(SQLite는 NULL끼리 UNIQUE 충돌을 안 봄)
    # 같은 번호로 같은 문구를 여러 번 보내도 매번 정상적으로 기록된다.
    conn.execute(
        "INSERT INTO messages (phone_number, body, direction, dedup_key, created_at, thread_id) VALUES (?,?,'out',NULL,?,?)",
        (phone_number, body, now_local(), thread_id),
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


# ── 서버 종료 (대시보드 우측 상단 톱니바퀴 메뉴) ──────────────────
@app.route("/api/shutdown", methods=["POST"])
def api_shutdown():
    """이 프로세스(app.py)뿐 아니라 별도로 떠 있는 watch_daemon.py까지 같이
    내린다 — 서버만 죽고 감시 데몬은 계속 돌아서 어중간한 상태로 남는 걸
    막기 위해서다. 응답을 먼저 보낸 뒤 별도 스레드에서 잠깐 기다렸다가
    종료해야 브라우저가 "서버 종료 완료" 응답을 정상적으로 받는다.

    os._exit(0)을 쓰는 이유: app.run(use_reloader=True)는 실제로는
    부모(감시)+자식(진짜 서버) 두 프로세스 구조인데, 자식이 종료 코드
    0으로 끝나면 부모도 그대로 따라 종료된다(재시작 트리거는 코드 3인
    경우뿐). sys.exit()는 스레드 안에서는 그 스레드만 끝낼 뿐 프로세스
    전체를 못 내리므로 os._exit()로 확실하게 끝낸다."""
    def _shutdown_later():
        time.sleep(0.5)
        try:
            subprocess.run(
                [
                    "powershell", "-NoProfile", "-Command",
                    "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
                    "Where-Object { $_.CommandLine -match 'watch_daemon\\.py' } | "
                    "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }",
                ],
                capture_output=True,
                timeout=10,
            )
        except Exception as e:
            print(f"[서버 종료] watch_daemon 종료 시도 실패: {e!r}")
        os._exit(0)

    threading.Thread(target=_shutdown_later, daemon=True).start()
    return jsonify({"ok": True})


if __name__ == "__main__":
    # use_reloader=True: app.py/db.py를 git pull로 덮어써도 파일 변경을 감지해
    # 프로세스를 알아서 재시작한다(매번 손으로 껐다 켤 필요 없음). debug=True를
    # 켜서 얻는 부작용(인터랙티브 디버거)은 host="0.0.0.0"으로 네트워크에
    # 열려있는 이 서버에서는 원격 코드실행 위험이라 debug는 그대로 꺼둔 채
    # use_reloader만 켠다.
    # threaded=True: 기본(False)이면 요청을 한 번에 하나씩만 처리해서, 느린
    # 요청 하나가 그 뒤의 다른 요청(새 수신 문자 저장, 대시보드 조회 등)을
    # 전부 막아버린다 — 자동발송은 별도 스레드로 넘겨서 이미 웬만큼
    # 피했지만(_dispatch_auto_reply() 참고), 여러 요청이 동시에 몰리는
    # 상황 자체를 근본적으로 막기 위해 이중으로 켜둔다.
    app.run(host="0.0.0.0", port=8060, debug=False, use_reloader=True, threaded=True)
