#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Consistency checker for Rishiri Kelp Forecast System.
Based on CLAUDE.md "3 Consistency Prevention Rules".

Usage:
    python check_consistency.py

Exit code:
    0 ... All checks passed
    1 ... One or more ERRORs detected
"""
import io, sys
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

import ast
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

ROOT = Path(__file__).parent
ERRORS   = []
WARNINGS = []
PASSES   = []

def ok(msg):    PASSES.append(f"  OK  {msg}")
def warn(msg):  WARNINGS.append(f"  WARN {msg}")
def error(msg): ERRORS.append(f"  ERROR {msg}")


# ============================================================
# ルール1: スコア色閾値の整合性
# ============================================================
def check_score_color_thresholds():
    """Python _score_color() の閾値が JS の scoreColor() と一致するか確認する"""
    # Python側: start.py の _score_color()
    start_py = (ROOT / "start.py").read_text(encoding="utf-8")
    m = re.search(
        r'def _score_color\(score.*?\).*?if score >= (\d+).*?if score >= (\d+)',
        start_py, re.DOTALL
    )
    if not m:
        error("start.py: _score_color() の閾値を解析できませんでした")
        return
    py_upper, py_lower = int(m.group(1)), int(m.group(2))

    # JS側: kelp_drying_map.html の scoreColor (複数箇所)
    html = (ROOT / "kelp_drying_map.html").read_text(encoding="utf-8")
    js_matches = re.findall(
        r'scoreColor\s*=\s*(?:score|s)\s*=>\s*(?:score|s)\s*>=\s*(\d+).*?(?:score|s)\s*>=\s*(\d+)',
        html
    )
    if not js_matches:
        error("kelp_drying_map.html: scoreColor 関数の閾値を解析できませんでした")
        return

    for js_upper, js_lower in js_matches:
        js_upper, js_lower = int(js_upper), int(js_lower)
        if js_upper != py_upper or js_lower != py_lower:
            error(
                f"scoreColor 閾値の乖離: Python={py_upper}/{py_lower}点 ≠ JS={js_upper}/{js_lower}点\n"
                f"    → start.py _score_color() に合わせて kelp_drying_map.html を修正してください"
            )
        else:
            ok(f"scoreColor 閾値一致: Python/JS ともに {py_upper}/{py_lower}点")


# ============================================================
# ルール1: アイコンパスの整合性
# ============================================================
def check_icon_paths():
    """service-worker.js と kelp_drying_map.html のアイコンパスが一致するか確認する"""
    sw = (ROOT / "service-worker.js").read_text(encoding="utf-8")
    html = (ROOT / "kelp_drying_map.html").read_text(encoding="utf-8")

    sw_icons  = re.findall(r"(?:icon|badge):\s*'(/static/[^']+\.png)'", sw)
    html_icons = re.findall(r"(?:icon|badge):\s*'(/static/[^']+\.png)'", html)

    sw_set   = set(sw_icons)
    html_set = set(html_icons)

    only_in_sw   = sw_set - html_set
    only_in_html = html_set - sw_set

    if only_in_sw:
        warn(f"service-worker.js にあって kelp_drying_map.html にないアイコンパス: {only_in_sw}")
    if only_in_html:
        error(
            f"kelp_drying_map.html にあって service-worker.js にないアイコンパス: {only_in_html}\n"
            f"    → パスを揃えるか、service-worker.js に追記してください"
        )

    # 実ファイル存在チェック
    all_paths = sw_set | html_set
    for p in sorted(all_paths):
        full = ROOT / p.lstrip("/")
        if not full.exists():
            error(f"アイコンファイルが存在しない: {p}  (期待パス: {full})")
        else:
            ok(f"アイコンファイル存在: {p}")

    if not only_in_sw and not only_in_html:
        ok("アイコンパス: service-worker.js と kelp_drying_map.html で一致")


# ============================================================
# ルール1: valid_types の整合性
# ============================================================
def check_valid_types():
    """start.py の valid_types と kelp_drying_map.html の ALL_TYPES / _fieldLayers が一致するか確認する"""
    start_py = (ROOT / "start.py").read_text(encoding="utf-8")
    html     = (ROOT / "kelp_drying_map.html").read_text(encoding="utf-8")

    # Python: valid_types タプル
    m = re.search(r"valid_types\s*=\s*\(([^)]+)\)", start_py)
    if not m:
        error("start.py: valid_types タプルを解析できませんでした")
        return
    py_types = set(re.findall(r"'(\w+)'", m.group(1)))

    # JS: ALL_TYPES 配列
    m2 = re.search(r"ALL_TYPES\s*=\s*\[([^\]]+)\]", html)
    if not m2:
        error("kelp_drying_map.html: ALL_TYPES 配列を解析できませんでした")
        return
    js_types = set(re.findall(r"'(\w+)'", m2.group(1)))

    only_py = py_types - js_types
    only_js = js_types - py_types

    if only_py:
        error(
            f"valid_types 乖離: start.py にあって ALL_TYPES にない型: {only_py}\n"
            f"    → kelp_drying_map.html の ALL_TYPES に追加し、loadField{list(only_py)[0].capitalize()}() を実装してください"
        )
    if only_js:
        error(
            f"valid_types 乖離: ALL_TYPES にあって start.py にない型: {only_js}\n"
            f"    → start.py の valid_types と get_analysis_field() に追加してください"
        )
    if not only_py and not only_js:
        ok(f"valid_types 一致: {sorted(py_types)}")

    # JS: _fieldLayers オブジェクトのキー
    m3 = re.search(r"_fieldLayers\s*=\s*\{([^}]+)\}", html)
    if m3:
        fl_keys = set(re.findall(r"(\w+)\s*:", m3.group(1)))
        only_layers = py_types - fl_keys
        if only_layers:
            error(f"_fieldLayers にキーが不足: {only_layers}")
        else:
            ok(f"_fieldLayers キー一致: {sorted(fl_keys)}")


# ============================================================
# ルール2: SW キャッシュバージョンの一貫性
# ============================================================
def check_sw_cache_version():
    """service-worker.js の3つの CACHE_NAME がすべて同じバージョン文字列か確認する"""
    sw_text = (ROOT / "service-worker.js").read_text(encoding="utf-8")
    names = re.findall(r"const \w+CACHE\w*\s*=\s*'([^']+)'", sw_text)
    if not names:
        warn("service-worker.js: CACHE_NAME 定数が見つかりませんでした")
        return

    # バージョン番号を抽出（例: v2-6-1 → "v2-6-1"）
    versions = [re.search(r'v[\d-]+', n) for n in names]
    version_strs = [v.group() if v else None for v in versions]

    unique = set(v for v in version_strs if v)
    if len(unique) > 1:
        error(f"service-worker.js: CACHE_NAME のバージョンが不一致: {list(zip(names, version_strs))}")
    elif unique:
        ok(f"SW キャッシュバージョン統一: {unique.pop()} ({len(names)}定数)")
    else:
        warn("service-worker.js: バージョン番号を解析できませんでした")


# ============================================================
# ルール1: 必須静的ファイルの存在チェック
# ============================================================
def check_required_static_files():
    """manifest.json / PWAで必要なファイルが実在するか確認する"""
    required = [
        "static/icons/icon.svg",
        "static/icons/icon-192x192.png",
        "static/icons/badge-72x72.png",
        "static/img/logo.png",
        "service-worker.js",
        "manifest.json",
    ]
    for rel in required:
        p = ROOT / rel
        if not p.exists():
            error(f"必須ファイルが存在しない: {rel}")
        else:
            ok(f"必須ファイル存在: {rel}")


# ============================================================
# ルール2: オフライン用に保存するファイルの一覧
# ============================================================
class OfflineListError(Exception):
    """保存リストや配信設定を正しく読み取れなかった"""


# 文字列（' " `）、コメント、カンマだけを受け付ける。それ以外が混ざっていれば読み取り失敗にする
_JS_LIST_TOKEN = re.compile(
    r"""\s+|//[^\n]*|/\*.*?\*/|(?P<comma>,)|(?P<q>['"`])(?P<url>(?:(?!(?P=q))[^\\\n$])+)(?P=q)""", re.S)


def _read_js_list(source, name):
    """`const NAME = [ ... ];` の文字列を返す。読み取れない書き方が1つでもあれば例外"""
    starts = list(re.finditer(rf"^(?:const|let|var)\s+{name}\s*=\s*\[", source, re.M))
    if len(starts) != 1:
        raise OfflineListError(f"service-worker.js: {name} の定義が1つに決まらない（{len(starts)}件）")
    urls, pos, need_comma = [], starts[0].end(), False
    while source[pos:pos + 1] != "]":
        token = _JS_LIST_TOKEN.match(source, pos)
        if not token or (token["url"] and need_comma) or (token["comma"] and not need_comma):
            line = source.count("\n", 0, pos) + 1
            raise OfflineListError(f"service-worker.js:{line}: {name} を読み取れない（文字列だけを並べる）")
        if token["url"]:
            urls.append(token["url"])
            need_comma = True
        elif token["comma"]:
            need_comma = False
        pos = token.end()
    if not re.match(r"\]\s*;", source[pos:]):
        raise OfflineListError(f"service-worker.js: {name} の終わりを読み取れない")
    if not urls:
        raise OfflineListError(f"service-worker.js: {name} が空")
    return urls


def _render_serves(start_py):
    """Render（start.py）がそのパスでファイルを返すかを判定する関数を返す"""
    exact, folders = {}, {}
    for node in ast.parse(start_py).body:
        if not isinstance(node, ast.FunctionDef):
            continue
        for deco in node.decorator_list:
            if not (isinstance(deco, ast.Call) and ast.unparse(deco.func) == "app.route"):
                continue
            methods = [ast.literal_eval(k.value) for k in deco.keywords if k.arg == "methods"]
            if methods and "GET" not in methods[0]:
                continue
            rule = ast.literal_eval(deco.args[0])
            calls = {ast.unparse(c.func): c for c in ast.walk(node) if isinstance(c, ast.Call)}
            # os.path.join(BASE_DIR, 'a', 'b') の文字列部分が、返すファイル
            for call, found in (("send_file", exact), ("send_from_directory", folders)):
                if call in calls:
                    parts = [c.value for c in ast.walk(calls[call].args[0]) if isinstance(c, ast.Constant)]
                    found[rule.split("<")[0]] = "/".join(parts)
            if rule not in exact and "drying_map" in calls:
                exact[rule] = "kelp_drying_map.html"
    if "/" not in exact:
        raise OfflineListError("start.py: 配信するファイルのルートを読み取れない")

    def serves(path):
        if path in exact:
            return (ROOT / exact[path]).is_file()
        # Flaskは static/ を /static/ で配信する
        for prefix, folder in {**folders, "/static/": "static"}.items():
            if path.startswith(prefix) and (ROOT / folder / path[len(prefix):]).is_file():
                return True
        return False
    return serves


def _pages_serves(build_script, redirects):
    """Cloudflare Pages（public/ と _redirects）がそのパスでファイルを返すかを判定する関数を返す"""
    files = set()
    for name in ("TOP_LEVEL_FILES", "ICON_FILES"):
        m = re.search(rf"^{name}=\(\n(.*?)^\)", build_script, re.S | re.M)
        if not m:
            raise OfflineListError(f"build_pages_public.sh: {name} を読み取れない")
        files |= {"/" + f for f in m.group(1).split()}
    rewrites = {}
    for line in redirects.splitlines():
        parts = line.split("#")[0].split()
        if parts:
            if len(parts) != 3 or "*" in line or ":" in line:
                raise OfflineListError(f"_redirects を読み取れない行: {line}")
            rewrites[parts[0]] = parts[1]

    def serves(path, seen=()):
        if path in seen:
            return False  # 転送が一周する（/dashboard と /dashboard.html）
        seen = (*seen, path)
        if path in rewrites:
            return serves(rewrites[path], seen)
        # Pagesは /x.html を /x へ転送し、/x で x.html を返す
        if path.endswith(".html") and path in files:
            return serves(path[:-len(".html")], seen)
        return any(f in files and (ROOT / f.lstrip("/")).is_file() for f in (path, path + ".html"))
    return serves


class _PageFiles(HTMLParser):
    """画面が読み込む <script src> と <link rel="stylesheet" href>"""
    def __init__(self):
        super().__init__()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and attrs.get("src"):
            self.urls.append(attrs["src"])
        if tag == "link" and "stylesheet" in (attrs.get("rel") or "").lower().split() and attrs.get("href"):
            self.urls.append(attrs["href"])


def check_offline_files():
    """service-worker.js の保存リストが両方の配信先で取得でき、地図画面が読み込むファイルを漏れなく含むか確認する"""
    def read(path):
        return (ROOT / path).read_text(encoding="utf-8")

    sw = read("service-worker.js")
    try:
        required = _read_js_list(sw, "REQUIRED_RESOURCES")
        saved = required + _read_js_list(sw, "OPTIONAL_RESOURCES")
        hosts = {
            "Render": _render_serves(read("start.py")),
            "Pages": _pages_serves(read("scripts/build_pages_public.sh"), read("cloudflare/_redirects")),
        }
        checks = re.search(r"^const FILE_CHECKS = \{\n(.*?)^\};", sw, re.S | re.M)
        checked = set(re.findall(r"""^\s*['"]([^'"]+)['"]:\s*\{""", checks.group(1), re.M)) if checks else set()
        if not checked:
            raise OfflineListError("service-worker.js: FILE_CHECKS を読み取れない")
    except (OfflineListError, OSError, SyntaxError, ValueError) as e:
        error(f"オフライン用の保存リストを検査できない: {e}")
        return

    before = len(ERRORS)
    for url in saved:
        if url.startswith("https://"):
            continue
        if not url.startswith("/") or url.startswith("//"):
            error(f"オフライン用の保存リストは「/」か「https://」で始まるURLで書く: {url}")
        path = urlsplit(urljoin("https://site/", url)).path
        for host, serves in hosts.items():
            if not serves(path):
                error(f"オフライン用の保存リストに、{host}で配信されないURLがある: {url}")
    for url in required:
        if (url if url.startswith("https://") else url.split("?")[0]) not in checked:
            error(f"必須ファイルの内容検査が FILE_CHECKS にない: {url}")

    # URLは ?v= まで一致しないと、オフラインで使われない
    page = _PageFiles()
    page.feed(read("kelp_drying_map.html"))
    if not page.urls:
        error("kelp_drying_map.html が読み込むファイルを読み取れない")
    for url in page.urls:
        if urljoin("https://site/", url).replace("https://site", "", 1) not in saved:
            error(f"kelp_drying_map.html が読み込むのに、オフライン用の保存リストにない: {url}")
    if len(ERRORS) == before:
        ok(f"オフライン用の保存リスト: {len(saved)}件がRenderとPagesの両方で配信される（地図画面が読み込む{len(page.urls)}件を含む）")


# ============================================================
# ルール3: チャットボット contour パターンに島内分布関連キーワードがあるか
# ============================================================
def check_chatbot_patterns():
    """
    チャットボット PATTERNS の contour に「島内分布」「降水量分布」などの
    最低限のキーワードが含まれているか確認する。
    （各レイヤー名は respondContour() の説明文に含まれていればOK）
    """
    html = (ROOT / "kelp_drying_map.html").read_text(encoding="utf-8")

    # contour パターンのキーワード配列を抽出
    m = re.search(r"\{\s*id:\s*'contour'.*?kw:\s*\[([^\]]+)\]", html)
    if not m:
        warn("chatbot PATTERNS に contour パターンが見つかりません")
        return
    kw_str = m.group(1)

    # 最低限必要なキーワードのチェック（全レイヤー名は不要）
    required_kw = ["島内分布", "分布図", "降水量"]
    for kw in required_kw:
        if kw not in kw_str:
            warn(f"contour PATTERNS に推奨キーワード '{kw}' がありません")
        else:
            ok(f"contour パターンにキーワード存在: '{kw}'")

    # respondContour() が全レイヤー名を説明文に含んでいるか確認
    m2 = re.search(r"function respondContour\(.*?\{(.*?)\}", html, re.DOTALL)
    if m2:
        func_body = m2.group(1)
        for layer_label in ["乾燥スコア", "風速", "湿度", "気温", "降水量"]:
            if layer_label not in func_body:
                warn(f"respondContour() の説明文に '{layer_label}' が含まれていません")
            else:
                ok(f"respondContour() に説明あり: '{layer_label}'")


# ============================================================
# メイン
# ============================================================
if __name__ == "__main__":
    print("=" * 60)
    print("  利尻昆布干場予報システム 整合性チェック")
    print("  (CLAUDE.md 整合性の3大予防ルール)")
    print("=" * 60)
    print()

    check_score_color_thresholds()
    check_icon_paths()
    check_valid_types()
    check_sw_cache_version()
    check_offline_files()
    check_required_static_files()
    check_chatbot_patterns()

    print()
    print(f"[PASS]  {len(PASSES)} 件")
    for m in PASSES:
        print(m)

    print()
    if WARNINGS:
        print(f"[WARN]  {len(WARNINGS)} 件")
        for m in WARNINGS:
            print(m)

    print()
    if ERRORS:
        print(f"[ERROR] {len(ERRORS)} 件  ← 要修正")
        for m in ERRORS:
            print(m)
        print()
        print("結果: NG（ERRORあり）— デプロイ前に修正してください")
        sys.exit(1)
    else:
        print("結果: OK — 整合性チェック全通過")
        sys.exit(0)
