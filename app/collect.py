"""KOSIS와 관세청에서 월별 통계를 받아 app/data에 저장한다. 맥의 서버와 GitHub 자동 갱신이 함께 쓴다.

직접 실행하면 환경변수 KOSIS_API_KEY와 DATA_GO_KR_KEY(관세청, 없으면 건너뜀)로
모든 탭을 모은다: python3 app/collect.py
"""
import datetime as dt
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

APP = Path(__file__).resolve().parent
DATA = APP / "data"
API = os.environ.get(
    "KOSIS_API", "https://kosis.kr/openapi/Param/statisticsParameterData.do"
)

CUSTOMS_API = os.environ.get(
    "CUSTOMS_API", "https://apis.data.go.kr/1220000/Itemtrade/getItemtradeList"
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
    data["provisional"] = {p: v for p, v in early.items() if p not in data.get("values", {})}
    data["insight"] = load_extra("insights.json").get(tab_id)
    data["weeks"] = load_extra("weekly.json").get(tab_id)  # 주간 이슈 탭, 최신 주가 맨 앞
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
    for wait in (10, 30, None):  # KOSIS가 잠시 응답하지 않을 때가 있어 두 번 더 시도한다.
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                body = r.read().decode("utf-8", "replace")
            break
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if wait is not None:
                time.sleep(wait)
                continue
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


def request_customs(key, hs, start, end):
    """한 품목의 월별 {연월: [수출액(달러), 수출 중량(kg)]}. 조회 기간은 1년 이내여야 한다."""
    # 공공데이터포털은 키를 두 형태로 준다. 이미 인코딩된 키면 풀어서 한 번만 인코딩되게 한다.
    plain = urllib.parse.unquote(key) if "%" in key else key
    url = CUSTOMS_API + "?" + urllib.parse.urlencode(
        {"serviceKey": plain, "strtYymm": start, "endYymm": end, "hsSgn": hs})
    try:
        with urllib.request.urlopen(url, timeout=40) as r:
            body = r.read()
    except urllib.error.HTTPError as e:
        hint = " 인증키와 활용신청을 확인해 주세요." if e.code in (401, 403) else ""
        raise CollectError(f"관세청 자료 요청이 거절되었습니다. (HTTP {e.code}){hint}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        reason = getattr(e, "reason", None) or type(e).__name__
        raise CollectError(f"관세청 자료에 연결하지 못했습니다. ({reason})") from None
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise CollectError("관세청 응답을 읽지 못했습니다.") from None
    code = (root.findtext(".//resultCode") or root.findtext(".//returnReasonCode") or "").strip()
    if code not in ("00", "0"):
        text = root.findtext(".//returnAuthMsg") or root.findtext(".//resultMsg") or "알 수 없는 오류"
        raise CollectError(f"관세청 자료 오류: {text.strip()} (코드 {code or '없음'})")
    out = {}
    for item in root.iter("item"):
        found = re.fullmatch(r"(\d{4})\D?(\d{2})", (item.findtext("year") or "").strip())
        item_hs = (item.findtext("hsCode") or item.findtext("hsCd") or "").strip()
        if not found or item_hs != hs:  # 합계 행 등은 건너뛴다.
            continue
        period = found[1] + found[2]
        if period in out:
            raise CollectError(f"관세청 자료에 {period} 값이 여러 개 왔습니다. ({hs})")
        out[period] = [int(float((item.findtext(t) or "0").replace(",", ""))) for t in ("expDlr", "expWgt")]
    return out


def collect_customs(tab, key):
    c, today = tab["customs"], dt.date.today()
    saved = load_data(tab["id"]).get("products", {})
    products = {}
    for item in c["products"]:
        hs, old = item["hs"], saved.get(item["hs"], {})
        # 처음에는 전체를, 그다음부터는 정정될 수 있는 작년과 올해만 받는다.
        first = today.year - 1 if old else int(c["start"][:4])
        new = {}
        for year in range(first, today.year + 1):
            new.update(request_customs(key, hs, f"{year}01", min(f"{year}12", today.strftime("%Y%m"))))
        merged = {**old, **{p: v for p, v in new.items() if v[0] > 0 and v[1] > 0}}
        if not merged:
            raise CollectError(f"{item['name']} 자료가 비어 있습니다. ({hs})")
        products[hs] = dict(sorted(merged.items()))
    write_json(DATA / f"{tab['id']}.json", {
        "updated": dt.datetime.now().isoformat(timespec="seconds"), "products": products,
    })


def collect_index(tab, key):
    """여러 제품의 지수를 한 통계표에서 받는다. 코드 대신 제품 이름으로 항목을 찾는다."""
    c, today = tab["index"], dt.date.today()
    base = {"method": "getList", "apiKey": key, "format": "json", "jsonVD": "Y",
            "orgId": c["orgId"], "tblId": c["tblId"], "prdSe": "M"}

    # 1) 최근 몇 달만 받아 제품 이름에 맞는 코드를 찾는다.
    recent = (today - dt.timedelta(days=120)).strftime("%Y%m")
    span = {"startPrdDe": recent, "endPrdDe": today.strftime("%Y%m")}
    levels = {"objL1": "ALL"}
    try:
        sample = request_kosis({**base, **span, "itmId": "ALL", **levels})
    except CollectError as e:
        if e.code not in ("20", "21"):
            raise
        levels["objL2"] = "ALL"  # 분류가 두 단계인 통계표
        sample = request_kosis({**base, **span, "itmId": "ALL", **levels})

    def names(row):
        return [str(row.get(k) or "") for k in ("ITM_NM", "C1_NM", "C2_NM")]

    # 원화·달러·계약통화 기준이 나뉘어 있으면 정해 둔 기준만 쓴다.
    if any(c["basis"] in n for row in sample for n in names(row)):
        sample = [r for r in sample if any(c["basis"] in n for n in names(r))]
    codes = {}
    for item in c["products"]:
        found = {(r.get("ITM_ID"), r.get("C1"), r.get("C2")) for r in sample
                 if any(n.replace(" ", "") in item["match"] for n in names(r))}
        if len(found) > 1:
            raise CollectError(f"{item['name']}에 해당하는 항목이 여러 개입니다.")
        if found:
            codes[item["id"]] = found.pop()
        else:
            print(f"::notice::{tab['id']}: {item['name']} 항목을 찾지 못해 건너뜁니다.")
    if not codes:
        raise CollectError("통계표에서 제품 항목을 찾지 못했습니다.")

    # 2) 찾은 코드로 전체 기간을 받는다.
    saved, products = load_data(tab["id"]).get("products", {}), {}
    for pid, (itm, c1, c2) in codes.items():
        query = {**base, "itmId": itm, "objL1": c1,
                 "startPrdDe": c["start"], "endPrdDe": today.strftime("%Y%m")}
        if c2:
            query["objL2"] = c2
        new = {}
        for row in request_kosis(query):
            try:
                new[str(row["PRD_DE"])] = float(str(row["DT"]).replace(",", ""))
            except (KeyError, ValueError):
                continue
        if not new:
            raise CollectError(f"{pid} 자료가 비어 있습니다.")
        products[pid] = dict(sorted({**saved.get(pid, {}), **new}.items()))
    write_json(DATA / f"{tab['id']}.json", {
        "updated": dt.datetime.now().isoformat(timespec="seconds"), "products": products,
        "amounts": collect_amounts(tab, key, list(products)),
    })


def collect_amounts(tab, key, ids):
    """가격지수와 짝이 되는 제품별 수출액(달러)을 받는다. 물량은 화면에서 수출액 ÷ 가격으로 구한다."""
    c, today = tab["index"], dt.date.today()
    a = c["amount"]
    base = {"method": "getList", "apiKey": key, "format": "json", "jsonVD": "Y",
            "orgId": a["orgId"], "tblId": a["tblId"], "itmId": a["itmId"], "prdSe": "M",
            "endPrdDe": today.strftime("%Y%m")}
    saved, out = load_data(tab["id"]).get("amounts", {}), {}
    for item in (p for p in c["products"] if p["id"] in ids):
        code = item.get("amountCode")
        if not code:  # 코드를 모르는 제품은 최근 자료에서 이름으로 찾는다.
            recent = (today - dt.timedelta(days=120)).strftime("%Y%m")
            rows = request_kosis({**base, "objL1": "ALL", "startPrdDe": recent})
            found = {(r["C1"], str(r.get("C1_NM")).strip()) for r in rows if item["amountMatch"] in str(r.get("C1_NM"))}
            exact = {f for f in found if f[1] == item["amountMatch"]}
            found = exact or found
            if len(found) != 1:
                print(f"::notice::{tab['id']}: {item['name']} 수출액 항목을 정하지 못해 건너뜁니다. {sorted(n for _, n in found)}")
                continue
            code = found.pop()[0]
        new = {}
        for row in request_kosis({**base, "objL1": code, "startPrdDe": c["start"]}):
            try:
                new[str(row["PRD_DE"])] = int(float(str(row["DT"]).replace(",", "")))
            except (KeyError, ValueError):
                continue
        if not new:
            raise CollectError(f"{item['name']} 수출액이 비어 있습니다.")
        out[item["id"]] = dict(sorted({**saved.get(item["id"], {}), **new}.items()))
    return out


def collect_all(key, customs_key=""):
    """모든 탭을 모으고 {탭 id: 오류 문구}를 돌려준다. 한 탭이 실패해도 나머지는 모은다."""
    errors = {}
    for tab in load_tabs():
        try:
            if "weekly" in tab:  # 사람이 쓰는 탭이라 모을 자료가 없다.
                continue
            if "index" in tab:
                collect_index(tab, key)
            elif "customs" not in tab:
                collect(tab, key)
            elif customs_key:
                collect_customs(tab, customs_key)
        except CollectError as e:
            errors[tab["id"]] = str(e)
    return errors


if __name__ == "__main__":
    api_key = os.environ.get("KOSIS_API_KEY", "").strip()
    if not api_key:
        sys.exit("KOSIS_API_KEY가 없습니다.")
    customs = os.environ.get("DATA_GO_KR_KEY", "").strip()
    if not customs:
        print("::notice::DATA_GO_KR_KEY가 없어 관세청 자료는 건너뜁니다.")
    failed = collect_all(api_key, customs)
    for tab_id, message in failed.items():
        print(f"{tab_id}: {message}", file=sys.stderr)
    sys.exit(1 if failed else 0)
