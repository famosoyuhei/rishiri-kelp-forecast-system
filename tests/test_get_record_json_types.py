"""
GET /record/<name>/<date> がnumpyの型を返して500になる不具合の再現テスト。

did_dry列に空欄が1行もないと、pandasは列をbool型として読み、値がnumpy.bool_になる。
jsonifyはこれを変換できない。空欄が混ざるとobject型になりPythonのboolのまま残るため、
空欄混在のケースは修正前から成功する（応答が変わらないことの確認用）。

Run from project root:
    python -m pytest tests/test_get_record_json_types.py -v
"""
import pytest

import start

HEADER = ("date,name,result,stop_cause,did_dry,collection_time,"
          "recorded_at,correction_count,correction_reason\n")
NAME = "H_1631_1434"


@pytest.fixture
def get_record(tmp_path, monkeypatch):
    """1行ごとの (did_dry, correction_reason) からCSVを作り、行番号で記録を取得する。"""
    path = tmp_path / "hoshiba_records.csv"
    monkeypatch.setattr(start, "RECORD_FILE", str(path))
    # Redisには一切触れず、このCSVだけを読ませる
    monkeypatch.setattr(start, "_records_redis_restore", lambda: True)
    monkeypatch.setattr(start, "_obs_redis_get", lambda key: "exists")
    client = start.app.test_client()

    def _get(rows, index):
        path.write_text(HEADER + "".join(
            f"2026-07-{i + 1:02d},{NAME},完全乾燥,,{did_dry},15:00,"
            f"2026-07-{i + 1:02d}T16:00:00+09:00,0,{reason}\n"
            for i, (did_dry, reason) in enumerate(rows)
        ), encoding="utf-8")
        return client.get(f"/record/{NAME}/2026-07-{index + 1:02d}")

    return _get


@pytest.mark.parametrize("column, index, expected", [
    (["True", "True"], 0, True),
    (["False", "False"], 0, False),
    (["True", "", "False"], 0, True),
    (["True", "", "False"], 1, None),
    (["True", "", "False"], 2, False),
], ids=["all-true", "all-false", "mixed-true", "mixed-blank", "mixed-false"])
def test_did_dry_is_returned_as_json_bool_or_null(get_record, column, index, expected):
    res = get_record([(v, "") for v in column], index)

    assert res.status_code == 200, res.get_json()
    assert res.get_json() == {
        "exists": True,
        "record": {
            "date": f"2026-07-{index + 1:02d}",
            "name": NAME,
            "result": "完全乾燥",
            "stop_cause": None,
            "did_dry": expected,
            "collection_time": "15:00",
            "recorded_at": f"2026-07-{index + 1:02d}T16:00:00+09:00",
            "correction_count": 0,
            "correction_reason": None,
        },
    }


@pytest.mark.parametrize("reasons", [["12", "34"], ["1.5", "2.5"]],
                         ids=["int-column", "float-column"])
def test_numeric_looking_text_column_does_not_fail(get_record, reasons):
    """訂正理由が数字だけの列でも失敗しない。

    数値として読むか文字のまま読むかはCSVの読み込み側が決めるため、ここでは値だけを見る。
    """
    res = get_record([("", r) for r in reasons], 0)

    assert res.status_code == 200, res.get_json()
    assert str(res.get_json()["record"]["correction_reason"]) == reasons[0]
