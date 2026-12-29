"""check_consistency.py が、オフライン用の保存リストの誤りを見逃さないこと"""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
FILES = ["check_consistency.py", "start.py", "kelp_drying_map.html", "service-worker.js", "all_spots_array.js",
         "offline.html", "dashboard.html", "rishiri_island_lp.html", "manifest.json", "favicon.svg", "app_icon.png",
         "scripts/build_pages_public.sh", "cloudflare/_redirects"]


@pytest.fixture
def check(tmp_path):
    """1か所だけ書き換えた写しで検査を実行し、(終了コード, 出力) を返す"""
    for name in FILES:
        (tmp_path / name).parent.mkdir(exist_ok=True)
        shutil.copy(REPO / name, tmp_path / name)
    shutil.copytree(REPO / "static", tmp_path / "static")

    def run(name=None, old="", new=""):
        if name:
            path = tmp_path / name
            text = path.read_text(encoding="utf-8")
            assert text.count(old) == 1
            path.write_text(text.replace(old, new), encoding="utf-8")
        done = subprocess.run([sys.executable, "check_consistency.py"], cwd=tmp_path, capture_output=True)
        return done.returncode, done.stdout.decode("utf-8")
    return run


def test_current_list_passes(check):
    code, out = check()
    assert code == 0, out


@pytest.mark.parametrize("entry, message", [
    ('"/static/css/main.css"', "Renderで配信されないURLがある: /static/css/main.css"),
    ("`/static/css/main.css`", "Renderで配信されないURLがある: /static/css/main.css"),
    ("'static/css/main.css'", "Renderで配信されないURLがある: static/css/main.css"),
    ("'manifest.json'", "で始まるURLで書く: manifest.json"),
    ("'./manifest.json'", "で始まるURLで書く: ./manifest.json"),
    # リポジトリにはあるが、Renderは配信せず、Pagesは転送が一周する
    ("'/dashboard.html'", "Renderで配信されないURLがある: /dashboard.html"),
    ("'/dashboard.html'", "Pagesで配信されないURLがある: /dashboard.html"),
    ("'/start.py'", "Renderで配信されないURLがある: /start.py"),
    ("'/rishiri_wind_names.js'", "Renderで配信されないURLがある: /rishiri_wind_names.js"),
    # Renderは static/ 全体を配信するが、Pagesには一部しかない
    ("'/static/img/logo.png'", "Pagesで配信されないURLがある: /static/img/logo.png"),
])
def test_wrong_entry_is_reported(check, entry, message):
    code, out = check("service-worker.js", "    '/manifest.json',\n", f"    '/manifest.json',\n    {entry},\n")
    assert code == 1
    assert message in out


def test_file_served_by_render_only_is_reported_for_pages_only(check):
    _, out = check("service-worker.js", "    '/manifest.json',\n", "    '/manifest.json',\n    '/static/img/logo.png',\n")
    assert "Renderで配信されない" not in out


def test_double_quotes_and_comments_are_read(check):
    code, out = check("service-worker.js", "    '/manifest.json',\n", '    // the "app" file\n    "/manifest.json", /* it\'s */\n')
    assert code == 0, out


@pytest.mark.parametrize("entry", ["...MORE_FILES", "BASE + '/x.js'", "'/a.js' '/b.js'", "`/${name}.js`"])
def test_unreadable_list_fails(check, entry):
    code, out = check("service-worker.js", "    '/manifest.json',\n", f"    '/manifest.json',\n    {entry},\n")
    assert code == 1
    assert "保存リストを検査できない" in out


@pytest.mark.parametrize("name, old, new", [
    ("service-worker.js", "const OPTIONAL_RESOURCES = [", "const OPTIONAL_FILES = ["),
    ("scripts/build_pages_public.sh", "TOP_LEVEL_FILES=(", "FILES=("),
    ("cloudflare/_redirects", "/dashboard       /dashboard.html          200", "/d/*  /dashboard.html  200"),
])
def test_unreadable_source_fails(check, name, old, new):
    code, out = check(name, old, new)
    assert code == 1
    assert "保存リストを検査できない" in out


def test_required_file_without_content_check_is_reported(check):
    code, out = check("service-worker.js", "    '/offline.html': { type", "    '/other.html': { type")
    assert code == 1
    assert "内容検査が FILE_CHECKS にない: /offline.html" in out


@pytest.mark.parametrize("tag", ["<script defer src='/extra.js'></script>", "<link href='extra.css' rel='stylesheet'>"])
def test_file_the_map_loads_must_be_saved(check, tag):
    code, out = check("kelp_drying_map.html", '<script src="all_spots_array.js?v=20251010"></script>',
                      '<script src="all_spots_array.js?v=20251010"></script>' + tag)
    assert code == 1
    assert "オフライン用の保存リストにない" in out
