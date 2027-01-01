"""외부에 공개하는 읽기 전용 페이지를 만든다. 비공개 탭("private": true)은 어디에도 넣지 않는다.

- python3 app/publish.py site <폴더>  : 보기용 페이지(index.html, state.json)를 만든다.
- python3 app/publish.py repo <폴더>  : GitHub에 올릴 파일만 골라 복사한다.
"""
import json
import shutil
import sys
from pathlib import Path

from collect import APP, DATA, load_data, load_tabs

LOCAL = "const STATE_URL = '/api/state';"


def public_tabs():
    return [t for t in load_tabs() if not t.get("private")]


def site(out):
    out.mkdir(parents=True, exist_ok=True)
    html = (APP / "web" / "index.html").read_text(encoding="utf-8")
    if html.count(LOCAL) != 1:
        sys.exit("index.html에서 자료 주소를 찾지 못했습니다.")
    html = html.replace(LOCAL, "const STATE_URL = 'state.json';")
    tabs = [{**{k: v for k, v in t.items() if k != "kosis"}, **load_data(t["id"])}
            for t in public_tabs()]
    (out / "index.html").write_text(html, encoding="utf-8")
    (out / "state.json").write_text(
        json.dumps({"readOnly": True, "tabs": tabs}, ensure_ascii=False), encoding="utf-8")


def repo(out):
    app = out / "app"
    (app / "web").mkdir(parents=True, exist_ok=True)
    (app / "data").mkdir(exist_ok=True)
    for name in ("collect.py", "publish.py", "web/index.html"):
        shutil.copyfile(APP / name, app / name)
    (app / "tabs.json").write_text(
        json.dumps(public_tabs(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for t in public_tabs():
        shutil.copyfile(DATA / f"{t['id']}.json", app / "data" / f"{t['id']}.json")
    early = APP / "provisional.json"
    if early.exists():
        ids = {t["id"] for t in public_tabs()}
        kept = {k: v for k, v in json.loads(early.read_text(encoding="utf-8")).items() if k in ids}
        (app / "provisional.json").write_text(
            json.dumps(kept, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    shutil.copytree(APP / "github", out, dirs_exist_ok=True)


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("site", "repo"):
        sys.exit(__doc__)
    {"site": site, "repo": repo}[sys.argv[1]](Path(sys.argv[2]))
