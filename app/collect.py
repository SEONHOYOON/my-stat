"""KOSIS에서 월별 통계를 받아 app/data에 저장한다. 맥의 서버와 GitHub 자동 갱신이 함께 쓴다.

직접 실행하면 환경변수 KOSIS_API_KEY로 모든 탭을 모은다: python3 app/collect.py
"""
import datetime as dt
import json
import os
import re
import statistics
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

APP = Path(__file__).resolve().parent
DATA = APP / "data"
API = os.environ.get(
    "KOSIS_API", "https://kosis.kr/openapi/Param/statisticsParameterData.do"
)

ERRORS = {
    "10": "인증키가 없습니다.",
    "11": "인증키가 올바르지 않거나 만료되었습니다. KOSIS에서 확인해 주세요.",
    "20": "요청에 필요한 값이 빠졌습니다. (설정 문제)",
    "21": "요청 값이 잘못되었습니다. (설정 문제)",
    "30": "조회된 자료가 없습니다.",
    "31": "한 번에 받을 수 있는 양을 넘었습니다.",
    "40": "호출 횟수 제한에 걸렸습니다. 잠시 뒤 다시 눌러 주세요.",
    "50": "KOSIS 서버 오류입니다. 잠시 뒤 다시 눌러 주세요.",
}


class CollectError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def load_tabs():
    return json.loads((APP / "tabs.json").read_text(encoding="utf-8"))


def load_extra(name):
    path = APP / name
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def load_data(tab_id):
    """저장된 값에, KOSIS에 아직 없는 달의 잠정치를 "provisional"로 덧붙여 돌려준다.

    잠정치(app/provisional.json)는 정부가 먼저 발표한 값이다. KOSIS에 같은 달 값이
    들어오면 그 잠정치는 자동으로 빠진다. 코멘트(app/insights.json)도 함께 붙인다.
    """
    path = DATA / f"{tab_id}.json"
    data = {"updated": None, "values": {}}
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
    early = load_extra("provisional.json").get(tab_id, {})
    data["provisional"] = {p: v for p, v in early.items() if p not in data["values"]}
    data["insight"] = load_extra("insights.json").get(tab_id)
    return data


def write_json(path, obj, mode=0o644):
    """쓰다가 꺼져도 기존 파일이 깨지지 않도록 임시 파일에 쓴 뒤 바꾼다."""
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def request_kosis(params):
    url = API + "?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            body = r.read().decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        # 주소에 인증키가 들어 있으므로 오류에 주소를 싣지 않는다.
        reason = getattr(e, "reason", None) or type(e).__name__
        raise CollectError(f"KOSIS에 연결하지 못했습니다. ({reason})") from None
    try:
        result = json.loads(body)
    except ValueError:
        raise CollectError("KOSIS 응답을 읽지 못했습니다.") from None
    if isinstance(result, dict):
        code = str(result.get("err", ""))
        text = ERRORS.get(code) or result.get("errMsg") or "알 수 없는 오류입니다."
        raise CollectError(f"{text} (코드 {code})", code)
    return result


def collect(tab, key):
    k = tab["kosis"]
    rows, error = None, None
    for obj in k["objL1"]:
        try:
            rows = request_kosis({
                "method": "getList", "apiKey": key, "format": "json", "jsonVD": "Y",
                "orgId": k["orgId"], "tblId": k["tblId"], "itmId": k["itmId"],
                "objL1": obj, "prdSe": k["prdSe"],
                "startPrdDe": k["start"], "endPrdDe": dt.date.today().strftime("%Y%m"),
            })
            break
        except CollectError as e:
            error = error or e
            if e.code not in ("20", "21", "30"):
                raise
    if rows is None:
        raise error

    new = {}
    for row in rows:
        period, value = str(row.get("PRD_DE", "")), str(row.get("DT", "")).replace(",", "")
        if not re.fullmatch(r"\d{6}", period):
            continue
        try:
            number = float(value)
        except ValueError:
            continue
        if period in new and new[period] != number:
            raise CollectError("한 달에 값이 여러 개 왔습니다. 통계표 구성이 바뀐 것 같습니다.")
        new[period] = int(number) if number.is_integer() else number
    if not new:
        raise CollectError("받은 자료에 쓸 수 있는 값이 없습니다.")

    saved = load_data(tab["id"])
    common = [new[p] / saved["values"][p] for p in new if saved["values"].get(p)]
    if common and not 0.5 < statistics.median(common) < 2:
        raise CollectError("기존 값과 크기가 크게 달라 저장하지 않았습니다. 단위가 바뀐 것 같습니다.")
    values = dict(sorted({**saved["values"], **new}.items()))
    write_json(DATA / f"{tab['id']}.json", {
        "updated": dt.datetime.now().isoformat(timespec="seconds"), "values": values,
    })


def collect_all(key):
    """모든 탭을 모으고 {탭 id: 오류 문구}를 돌려준다. 한 탭이 실패해도 나머지는 모은다."""
    errors = {}
    for tab in load_tabs():
        try:
            collect(tab, key)
        except CollectError as e:
            errors[tab["id"]] = str(e)
    return errors


if __name__ == "__main__":
    api_key = os.environ.get("KOSIS_API_KEY", "").strip()
    if not api_key:
        sys.exit("KOSIS_API_KEY가 없습니다.")
    failed = collect_all(api_key)
    for tab_id, message in failed.items():
        print(f"{tab_id}: {message}", file=sys.stderr)
    sys.exit(1 if failed else 0)
