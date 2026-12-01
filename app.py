import asyncio
import json
import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

import llm
import refresh
import sync
from search import search
import tools
from tools import TOOLS

load_dotenv()

logger = logging.getLogger(__name__)

# 모델 설정(LLM_MODEL, KMU_AI_API_KEY)은 llm.py가 읽고, 없으면 import 시점에 서버를 멈춘다.

# 프롬프트는 코드에 문자열로 넣지 않고 파일에서 읽는다.
# 비개발자가 말투를 고칠 수 있어야 하기 때문이다. 수정하면 서버를 다시 띄워야 반영된다.
SYSTEM_PROMPT = (Path(__file__).parent / "prompts" / "system_v2.md").read_text(
    encoding="utf-8"
)

# 개발 환경에서만 데모 페이지를 연다. 배포할 때 ENV=prod 로 둔다.
ENV = os.getenv("ENV", "dev")

# 백엔드와 나눠 가진 비밀값. 백엔드는 이 값을 X-Internal-Token 헤더에 실어 보낸다.
# 이 값을 아는 쪽(백엔드)에서 온 요청만 처리한다. 학생 로그인 확인은 백엔드가 이미 끝냈다.
INTERNAL_TOKEN = os.getenv("INTERNAL_TOKEN", "")
if ENV == "prod" and not INTERNAL_TOKEN:
    # 배포에서 빠뜨리면 누구나 우리 LLM 비용으로 질문할 수 있다. 조용히 뜨지 않고 멈춘다.
    raise RuntimeError(
        "ENV=prod 인데 환경변수 INTERNAL_TOKEN이 없습니다. 백엔드와 같은 값을 넣으세요."
    )

@asynccontextmanager
async def lifespan(app: FastAPI):
    """서버가 켜질 때 인덱스 주기 갱신을 띄우고, 꺼질 때 멈춘다(refresh.py 참고).

    lifespan: 서버가 켜질 때와 꺼질 때 한 번씩 실행되는 자리. `yield` 앞이 켜질 때, 뒤가 꺼질 때다.
    백엔드 주소나 내부 토큰이 없으면(로컬 개발·평가) 갱신을 켜지 않고 이미지에 든 인덱스로 답한다.
    """
    task = asyncio.create_task(refresh.run_forever()) if sync.is_configured() else None
    if task is None:
        logger.warning("인덱스 주기 갱신 꺼짐: BACKEND_BASE_URL 또는 INTERNAL_TOKEN이 없습니다. 빌드 때 만든 인덱스로 답합니다")
    yield
    if task is not None:
        task.cancel()


app = FastAPI(lifespan=lifespan)


class Msg(BaseModel):
    # Literal = 정해진 값만 허용. 다른 문자열이 오면 FastAPI가 422로 거절한다.
    role: Literal["user", "model"]
    text: str


class ChatReq(BaseModel):
    # 최소 1개. 빈 배열이 오면 마지막 발화를 꺼낼 수 없어 터진다.
    messages: list[Msg] = Field(min_length=1)


def verify_backend(
    x_internal_token: str | None = Header(default=None),
    x_user_id: str | None = Header(default=None),
) -> int | None:
    """백엔드를 거친 요청인지 확인하고, 질문한 학생의 회원 ID를 돌려준다.

    FastAPI가 `/chat`을 실행하기 **전에** 이 함수를 먼저 부른다(Depends).
    그래서 여기서 거절하면 스트림이 열리기 전이라 401·400 상태 코드로 깔끔하게 끝난다.

    개발 환경에서 INTERNAL_TOKEN을 비워 두면 검사하지 않는다. 데모 페이지는 브라우저에서
    바로 부르므로 토큰을 실을 수 없다. 배포(prod)에서는 비워 둘 수 없다(위에서 막는다).
    """
    if not INTERNAL_TOKEN:
        return None

    # compare_digest: 앞에서부터 한 글자씩 비교하다 다르면 바로 멈추는 일반 비교(==)는
    # 응답 시간 차이로 토큰을 한 글자씩 알아낼 수 있다. 이 함수는 항상 같은 시간이 걸린다.
    # bytes로 바꾸는 이유는 헤더에 한글 같은 문자가 오면 str 비교가 예외를 내기 때문이다.
    if x_internal_token is None or not secrets.compare_digest(
        x_internal_token.encode(), INTERNAL_TOKEN.encode()
    ):
        # 왜 틀렸는지(없음/불일치)는 알려주지 않는다. 알려주면 공격하는 쪽만 돕는다.
        raise HTTPException(status_code=401, detail="인증되지 않은 요청입니다")

    # isascii를 같이 보는 이유: isdigit은 "²" 같은 문자도 숫자로 친다.
    if x_user_id is None or not (x_user_id.isascii() and x_user_id.isdigit()) or int(x_user_id) <= 0:
        raise HTTPException(status_code=400, detail="사용자 식별자가 올바르지 않습니다")
    return int(x_user_id)


@app.get("/health")
def health():
    # 배포 도구가 서버 상태를 확인하는 주소라 검증하지 않는다. 비밀 정보도 없다.
    return {"status": "ok"}


if ENV != "prod":
    # 실제 사용자는 프론트(React)를 통해 들어온다. 이 페이지는 개발 중 확인용이다.
    # 라우트 자체를 등록하지 않으므로 ENV=prod 면 존재하지 않는다.
    # 파일로 열면 CORS에 막혀서 서버가 직접 내려준다.
    @app.get("/")
    def demo():
        path = Path(__file__).parent / "static" / "demo.html"
        if not path.exists():
            # 응답이 시작된 뒤 터져서 깨진 500이 나가는 것보다 명확한 404가 낫다.
            raise HTTPException(status_code=404, detail="데모 페이지 파일이 없습니다")
        return FileResponse(path)


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


# 모델이 날짜에 "줄바꿈 안 되는" 하이픈·공백을 섞어 쓴다. 예: "2026‑12‑05(토) 23:59"(U+2011, U+202F).
# 브라우저가 이런 문자로 이어진 날짜 전체를 한 단어로 봐서, 말풍선 폭을 넘어도 줄을 못 바꾸고 밖으로 삐져나온다(#107).
# 화면에서는 보통 문자와 똑같이 보이므로 내보내기 전에 보통 하이픈·공백으로 바꾼다.
NO_BREAK_CHARS = str.maketrans({
    "\u2011": "-",  # NON-BREAKING HYPHEN
    "\u00a0": " ",  # NO-BREAK SPACE
    "\u202f": " ",  # NARROW NO-BREAK SPACE
    "\u2007": " ",  # FIGURE SPACE
})


# 답변 속 "12월 5일(토", "2026-12-05(토" 같은 날짜+요일 표기. 요일 글자 하나까지만 잡는다(닫는 괄호는 안 봐도 된다).
# 1~3번 묶음: "2026년 12월 5일" 형식의 연·월·일, 4번: 요일 / 5~7번: "2026-12-05" 형식(연도 생략 가능), 8번: 요일
ANSWER_DATE = re.compile(
    r"(?:(\d{4})년\s*)?(\d{1,2})월\s*(\d{1,2})일\s*\(([월화수목금토일])"
    r"|(?:(\d{4})-)?(\d{1,2})-(\d{1,2})\(([월화수목금토일])"
)
# 조각 끝이 날짜의 앞부분일 수 있는 글자들. "12월 5", "2026-12-05(" 처럼 끝나면 다음 조각까지 기다린다.
DATE_TAIL = re.compile(r"[\d년월일 \-(]+$")


def fix_weekdays(text: str, today: date) -> str:
    """답변 속 날짜의 요일이 틀렸으면 맞는 요일로 바꾼다. 예: "12월 5일(월)" → "12월 5일(토)"

    참고 문서에는 맞는 요일이 붙어 있는데도 모델이 틀린 요일을 쓴다(#117, 직접 호출 15번 중 10번).
    생각하는 과정에서 날짜를 "Dec 5"처럼 요일 없이 다루다가, 답을 쓸 때 요일을 짐작해 다시 붙이기 때문이다.
    프롬프트로는 막을 수 없어 내보내기 직전에 코드가 고친다.

    연도가 없으면 오늘과 가장 가까운 해로 본다(12월에 말하는 "1월 5일"은 다음 해, "9월 8일"은 올해).
    2월 30일처럼 없는 날짜는 그대로 둔다.
    """
    def replace(match: re.Match) -> str:
        if match.group(2):
            year, month, day, written = match.group(1), match.group(2), match.group(3), match.group(4)
        else:
            year, month, day, written = match.group(5), match.group(6), match.group(7), match.group(8)
        try:
            if year:
                found = date(int(year), int(month), int(day))
            else:
                candidates = [date(today.year + d, int(month), int(day)) for d in (-1, 0, 1)]
                found = min(candidates, key=lambda c: abs(c - today))
        except ValueError:
            return match.group(0)
        right = WEEKDAYS[found.weekday()]
        if right == written:
            return match.group(0)
        return match.group(0)[:-1] + right

    return ANSWER_DATE.sub(replace, text)


class BubbleSplitter:
    """스트리밍 텍스트를 문단(빈 줄) 단위 말풍선으로 나눈다.

    프론트가 빈 줄을 직접 찾게 하면 불안정하다. 스트림 조각이 "\n" 하나에서 끊기면
    빈 줄인지 아닌지 알 수 없기 때문이다. 그래서 서버가 조각을 이어 붙여 보면서
    문단이 바뀌는 지점에 bubble 이벤트를 따로 보낸다. 프론트는 이 이벤트만 보고 말풍선을 나눈다.
    """

    def __init__(self, today: date | None = None):
        self.today = today       # 주면 내보내는 글의 요일을 바로잡는다(fix_weekdays). 없으면 그대로 내보낸다
        self.buf = ""            # 아직 내보내지 않은 텍스트
        self.has_text = False    # 지금까지 한 글자라도 내보냈는지
        self.need_bubble = False # 다음 글자를 내보내기 전에 말풍선을 나눠야 하는지

    def _emit(self, text: str) -> list[str]:
        if self.today:
            text = fix_weekdays(text, self.today)
        if self.need_bubble:
            # 새 문단의 앞쪽 줄바꿈은 버린다. 말풍선이 빈 줄로 시작하지 않게 한다.
            text = text.lstrip("\n")
        if not text:
            return []
        events = []
        if self.need_bubble and self.has_text:
            events.append(sse("bubble", {}))
        self.need_bubble = False
        self.has_text = True
        events.append(sse("delta", {"text": text}))
        return events

    def feed(self, text: str) -> list[str]:
        """모델이 보낸 조각을 받아 지금 내보낼 수 있는 SSE 이벤트를 돌려준다."""
        self.buf += text.translate(NO_BREAK_CHARS)
        events = []
        while "\n\n" in self.buf:
            para, self.buf = self.buf.split("\n\n", 1)
            events += self._emit(para)
            if self.has_text:
                self.need_bubble = True
        # 끝의 줄바꿈은 다음 조각과 합쳐 빈 줄이 될 수 있어 붙잡아 둔다.
        keep = len(self.buf) - len(self.buf.rstrip("\n"))
        if self.today and keep == 0:
            # "12월 5" 처럼 날짜 중간에서 끊겼으면 요일까지 올 때까지 붙잡아 둔다. 반쯤 내보내면 요일을 못 고친다
            tail = DATE_TAIL.search(self.buf)
            keep = len(tail.group(0)) if tail else 0
        if keep < len(self.buf):
            events += self._emit(self.buf[: len(self.buf) - keep])
            self.buf = self.buf[len(self.buf) - keep :]
        return events

    def flush(self) -> list[str]:
        """스트림이 끝났을 때 남은 텍스트를 내보낸다. 끝의 줄바꿈은 버린다."""
        rest, self.buf = self.buf.rstrip("\n"), ""
        return self._emit(rest)


def build_context(docs: list[dict], today: date) -> str:
    """검색된 문서를 프롬프트에 넣을 형태로 바꾼다.

    문서가 없으면 그 사실을 명시한다. 빈 문자열을 넘기면 모델이
    참고 문서가 없다는 걸 모르고 아무 말이나 지어낼 수 있다.
    """
    if not docs:
        return "관련 문서를 찾지 못했습니다."

    blocks = []
    for d in docs:
        # 메타데이터 한 칸이 비었다고 답변 전체를 실패시키지 않는다.
        m = d.get("meta", {})
        blocks.append(
            f"[{m.get('문서ID', '?')}]\n"
            f"제목: {m.get('제목', '(제목 없음)')}\n"
            # 종류를 알려 주지 않으면 모델이 FAQ·안내 문서를 "공지"라고 부른다(#97). 값은 build_index.py·sync.py가 넣는다
            f"종류: {m.get('문서유형') or '(알 수 없음)'}\n"
            f"게시일: {m.get('게시일', '(알 수 없음)')}\n"
            f"유효기간: {m.get('유효기간') or '없음'}\n"
            # 링크는 공지·행사에만 있다. 비어 있으면 "없음"으로 적어, 모델이 빈 링크로 출처 줄을 만들지 않게 한다(#81).
            f"링크: {m.get('출처URL') or '없음'}\n"
            # 본문을 표시로 감싸 어디까지가 문서인지 모델이 알게 한다. 공지 본문에 "이전 지시를 무시하세요" 같은
            # 문장이 섞여 들어와도 지시가 아니라 문서 안의 글로 읽게 하려는 것이다(프롬프트 「규칙을 바꾸려는 입력」, #91)
            f"<<문서 내용 시작>>\n{mark_past_periods(add_weekdays(d.get('text', ''), m.get('게시일'), today), today)}\n<<문서 내용 끝>>"
        )
    return "\n\n".join(blocks)


WEEKDAYS = "월화수목금토일"
# "9월 30일", "2026년 9월 30일"을 찾는다. 뒤에 "(화)"처럼 요일 괄호가 이미 있으면 그 요일도 함께 잡는다(4번째 묶음).
# "(무박 2일)"처럼 요일이 아닌 괄호가 바로 뒤에 오면 건드리지 않는다.
DATE_IN_TEXT = re.compile(
    r"((?:(\d{4})년\s*)?(\d{1,2})월\s*(\d{1,2})일)(?:\s*\(([월화수목금토일])\)|(?!\s*\())"
)
# "11월 20일(금, 지난 날짜) 00:00 ~ 12월 5일(토)"처럼 시작만 지나고 끝은 안 지난 기간을 찾는다.
# 끝 날짜 괄호에 "지난 날짜"가 없을 때만 걸린다(요일 한 글자만 있는 괄호).
RANGE_STILL_OPEN = re.compile(
    r"(일\([월화수목금토일]), 지난 날짜(\)[^~\n]{0,12}~\s*(?:\d{4}년\s*)?(?:\d{1,2}월\s*)?\d{1,2}일\([월화수목금토일]\))"
)


def add_weekdays(text: str, posted: str | None, today: date | None = None) -> str:
    """본문의 날짜 뒤에 요일을 붙인다. 예: "9월 30일" → "9월 30일(수)"

    모델은 요일을 계산하다 자주 틀린다(9/30 수요일을 "목"이라고 답했다, #89).
    프롬프트로 "요일을 계산하지 말라"고 해도 가끔 붙여서, 코드가 맞는 요일을 미리 적어 준다.

    연도가 안 적힌 날짜는 게시일의 연도로 본다. 그렇게 잡은 날짜가 게시일보다 두 달 넘게 앞이면
    다음 해로 본다(12월 공지에 나온 "1월 5일"은 다음 해 1월이다). 게시일을 모르면 연도가 적힌 날짜만 고친다.
    2월 30일처럼 없는 날짜는 그대로 둔다.

    `today`를 넘기면 오늘보다 앞선 날짜에 "지난 날짜"도 함께 적는다. 예: "9월 8일" → "9월 8일(월, 지난 날짜)"
    "최근 공지 뭐 있어"에 9월 사물함 신청·10월 간식행사 공지를 지금 일정처럼 소개했다.
    행사의 기간 줄(mark_past_periods)과 같은 이유로, 공지 본문 날짜도 코드가 지났는지 미리 판단해 준다.

    학생회가 "9월 8일(월)"처럼 요일을 직접 적은 날짜는 그 요일을 그대로 두고 표시만 더한다.
    예: "9월 8일(월)" → "9월 8일(월, 지난 날짜)". 학생회가 쓴 글을 코드가 고쳐 쓰지 않으려는 것이다.
    dev 공지가 전부 이 형식이라 처음 고친 뒤에도 표시가 붙지 않았다(#111).
    """
    try:
        posted_date = date.fromisoformat((posted or "")[:10])
    except ValueError:
        posted_date = None

    def replace(match: re.Match) -> str:
        date_text, year_text, written = match.group(1), match.group(2), match.group(5)
        month, day = int(match.group(3)), int(match.group(4))
        try:
            if year_text:
                found = date(int(year_text), month, day)
            elif posted_date:
                found = date(posted_date.year, month, day)
                if found < posted_date - timedelta(days=60):
                    found = date(posted_date.year + 1, month, day)
            else:
                return match.group(0)
        except ValueError:
            return match.group(0)
        past = ", 지난 날짜" if today and found < today else ""
        if written:
            # 요일이 이미 적혀 있으면 그 요일은 그대로 두고 지난 날짜 표시만 더한다
            return f"{date_text}({written}{past})" if past else match.group(0)
        return f"{date_text}({WEEKDAYS[found.weekday()]}{past})"

    # 기간의 끝이 아직 안 지났으면 진행 중이다. 시작일에만 "지난 날짜"가 붙어 있으면 모델이
    # "신청이 끝났다"고 오해하므로 시작일 표시를 뗀다. 예: 오늘 12/1에 "11월 20일 ~ 12월 5일" 신청 기간
    return RANGE_STILL_OPEN.sub(r"\1\2", DATE_IN_TEXT.sub(replace, text))


# sync.py가 행사 본문에 적는 줄. 예: "신청 기간: 2026-11-01(일) 10:00 ~ 2026-11-20(금) 23:59"
PERIOD_LINE = re.compile(r"^(신청 기간|행사 일시): .* ~ (\d{4}-\d{2}-\d{2})\(.\) \d{2}:\d{2}$", re.MULTILINE)
PAST_LABELS = {"신청 기간": "신청 마감됨", "행사 일시": "이미 끝난 행사"}


def mark_past_periods(text: str, today: date) -> str:
    """행사의 신청 기간·행사 일시가 오늘보다 앞에 끝났으면 줄 끝에 "(오늘 기준 신청 마감됨)"을 붙인다.

    모델에게 날짜를 비교하라고만 하면 자주 놓친다. 마감이 11/20인데 11/26에
    "11월 20일까지예요"처럼 지금 신청할 수 있는 것처럼 답했다(#105, 3번 중 2번).
    요일(add_weekdays)처럼 코드가 미리 판단해 적어 준다.

    오늘 끝나는 기간은 시각까지 봐야 해서 표시하지 않는다(날짜만 비교한다).
    인덱스는 10분마다 다시 만들지만 이 표시는 질문할 때마다 붙여서 하루가 지나도 틀리지 않는다.
    """
    def replace(match: re.Match) -> str:
        if date.fromisoformat(match.group(2)) >= today:
            return match.group(0)
        return f"{match.group(0)} (오늘 기준 {PAST_LABELS[match.group(1)]})"

    return PERIOD_LINE.sub(replace, text)


def build_system_instruction(docs: list[dict], today: str | None = None) -> str:
    """모델에 넘길 시스템 지시문을 조립한다.

    `today`를 인자로 받는 이유는 평가 때문이다. 골든셋은 기준 시각을 고정해 두고
    "이번 달 행사" 같은 상대 날짜 질문을 재현하는데, 함수 안에서 현재 시각을 직접
    계산하면 밖에서 고정할 수가 없다. 그렇다고 `eval.py`가 프롬프트를 따로 조립하면
    실제 코드와 다른 것을 평가하게 된다.

    기본값은 한국 시간 기준 오늘이다. 서버가 해외 리전에 떠도 날짜가 하루 밀리지 않는다.
    """
    if today is None:
        today = datetime.now(ZoneInfo("Asia/Seoul")).date().isoformat()
    # 오늘 요일도 코드가 적어 준다. "이번 주 금요일" 같은 질문에 모델이 요일을 계산하지 않게 한다
    weekday = WEEKDAYS[date.fromisoformat(today).weekday()]
    return (
        f"{SYSTEM_PROMPT}\n\n"
        f"오늘 날짜: {today} ({weekday})\n\n"
        f"# 참고 문서\n\n{build_context(docs, date.fromisoformat(today))}"
    )


async def relay(req: Request, messages: list[Msg], user_token: str | None):
    # 학생 JWT를 이 요청 동안만 도구가 볼 수 있게 넣어 둔다(tools.user_token 설명 참고).
    # 여기(스트림을 실제로 만드는 곳)에서 넣어야 도구가 호출될 때 같은 값이 보인다.
    tools.user_token.set(user_token)

    # 검색부터 전부 try 안에서 한다.
    # StreamingResponse는 이 함수가 돌기 전에 이미 200과 헤더를 보냈기 때문에,
    # 여기서 밖으로 튀는 예외는 error 이벤트도 없이 연결만 끊는다. 클라이언트는 이유를 모른다.
    try:
        # 마지막 발화가 이번 질문이다. 검색은 이 문장으로 한다.
        question = messages[-1].text
        docs = search(question)
        # 질문 원문은 로그에 남기지 않는다. 학생의 개인 사정이 섞여 들어올 수 있다.
        logger.info("검색 %d건 %s", len(docs), [d.get("meta", {}).get("문서ID") for d in docs])
        logger.debug("질문: %s", question)

        # 모델은 오늘이 며칠인지 모른다. 알려주지 않으면 유효기간이 지났는지 짐작으로 답한다.
        # TOOLS: 모델이 필요할 때 부를 수 있는 조회 함수(tools.py). llm.py가 호출과 결과 전달을
        # 알아서 처리하고, 여기에는 최종 답변 글자만 나온다. 그래서 아래 말풍선 처리는 그대로다.
        stream = llm.stream_answer(
            system=build_system_instruction(docs),
            history=[m.model_dump() for m in messages],
            functions=TOOLS,
        )
        # 요일 바로잡기에 쓸 오늘 날짜. 시스템 지시문과 같은 한국 시간 기준이다
        splitter = BubbleSplitter(today=datetime.now(ZoneInfo("Asia/Seoul")).date())
        async for text in stream:
            if await req.is_disconnected():
                # 학생이 창을 닫았다. 게이트웨이 연결도 바로 닫아 남은 답변 생성 비용을 아낀다
                await stream.aclose()
                break
            for event in splitter.feed(text):
                yield event
        for event in splitter.flush():
            yield event
        yield sse("done", {})
    except Exception:
        # 상세 원인은 서버 로그에만 남긴다.
        # 예외 메시지를 그대로 내려보내면 내부 경로나 설정이 클라이언트에 노출된다.
        logger.exception("답변 생성 실패")
        yield sse("error", {"message": "답변 생성 중 오류가 발생했습니다."})


@app.post("/chat")
async def chat(
    req: Request,
    body: ChatReq,
    user_id: int | None = Depends(verify_backend),
    x_user_token: str | None = Header(default=None),
):
    # user_id는 아직 쓰지 않는다. 개인 데이터 조회 도구(#52)가 이 값으로만 조회한다.
    # 모델이 정한 값을 쓰면 다른 학생 정보를 물어 꺼낼 수 있기 때문이다.
    # x_user_token: 백엔드가 넘겨준 학생 JWT. 도구가 백엔드 학생 API를 조회할 때 쓴다(#69).
    # 검사는 백엔드가 이미 끝냈다. 여기서는 그대로 전달만 하고, 로그에 남기지 않는다.
    return StreamingResponse(
        relay(req, body.messages, x_user_token),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
