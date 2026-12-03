"""离线回归：用合成 Excel 数据经真实 API 填 Word / Excel，并核对下载文件。

    python scripts/fill_regression.py

无需模型密钥或已有账号；数据库、上传件、导出和索引仅存于临时目录。
"""
import io
import os
import secrets
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import jieba
from docx import Document
from fastapi.testclient import TestClient
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "samples/source/2025年三市主要经济指标.xlsx"
TEMPLATES = (
    ROOT / "samples/template/区域经济指标汇总表.xlsx",
    ROOT / "samples/template/区域经济运行情况申报表.docx",
)
HEADERS = ("城市", "GDP(亿元)", "增长率(%)", "常住人口(万人)", "规上工业增加值(亿元)")
# 独立期望值，见 samples/expected/期望结果.md；不使用接口自报的覆盖率作为判定。
EXPECTED = {
    "临江": (3482.65, 5.4, 268.4, 1126.30),
    "云溪": (2057.18, 4.1, 156.7, 623.45),
    "青川": (1486.92, 6.2, 98.3, 402.77),
}


def verify(blob, template, expected=EXPECTED):
    if template.suffix == ".xlsx":
        original = load_workbook(template).active
        result = load_workbook(io.BytesIO(blob), data_only=True).active
        if (result["A1"].value, result["A2"].style_id, result.column_dimensions["A"].width) != (
            original["A1"].value, original["A2"].style_id, original.column_dimensions["A"].width
        ):
            raise ValueError("Excel 标题、表头样式或列宽发生变化")
        rows = list(result.values)
    else:
        original = Document(template)
        result = Document(io.BytesIO(blob))
        if [p.text for p in original.paragraphs] != [p.text for p in result.paragraphs]:
            raise ValueError("Word 模板正文发生变化")
        rows = [tuple(cell.text.strip() for cell in row.cells) for row in result.tables[0].rows]

    first = rows.index(HEADERS)
    data = [r for r in rows[first + 1 :] if any(v is not None and str(v).strip() for v in r)]
    actual = {
        str(row[0]).strip().removesuffix("市"): tuple(
            round(float(str(v).replace(",", "").rstrip("%")), 2) if v not in (None, "") else None for v in row[1:]
        )
        for row in data
    }
    if len(data) != len(expected) or actual != expected:
        raise ValueError(f"逐格比对失败：期望 {expected}，实际 {data}")
    count = len(data) * len(HEADERS)
    print(f"[PASS] {template.suffix}：{count}/{count} 格正确")


def run(client, password):
    response = client.post("/api/auth/login", data={"username": "admin", "password": password})
    response.raise_for_status()
    client.headers["Authorization"] = "Bearer " + response.json()["access_token"]

    file_id = upload_source(client, SRC.name, SRC.read_bytes())
    workbook = load_workbook(SRC)
    sheet = workbook.active
    city_cell = next(cell for cell in sheet["A"] if str(cell.value).startswith("临江"))
    sheet.cell(row=city_cell.row, column=5).value = None
    partial = io.BytesIO()
    workbook.save(partial)
    partial_id = upload_source(client, "三市指标缺值样例.xlsx", partial.getvalue())

    for template in TEMPLATES:
        response = client.post("/api/templates/upload", files={"file": (template.name, template.read_bytes())})
        response.raise_for_status()
        template_id = response.json()["template_id"]
        fill_and_verify(client, template, template_id, file_id, "", EXPECTED)
        fill_and_verify(client, template, template_id, partial_id, "GDP 大于 2500 亿元",
                        {"临江": (*EXPECTED["临江"][:-1], None)})
        fill_and_verify(client, template, template_id, file_id, "GDP 大于 5000 亿元", "没有匹配的数据")
        fill_and_verify(client, template, template_id, file_id,
                        "GDP 大于 2500 亿元且财政收入大于 100 亿元", "财政收入")
        model_result = {"filters": {"numeric_filters": [{
            "keyword": "GDP(亿元)", "op": ">", "value": 2500, "unit": "亿", "has_unit": True,
            "base_value": 2500 * 10**8,
        }]}}
        with patch("routers.templates.parse_filter_with_llm", return_value=model_result):
            fill_and_verify(client, template, template_id, file_id, "地区生产总值大于2500亿元",
                            {"临江": EXPECTED["临江"]})
            fill_and_verify(client, template, template_id, file_id, "地区生产总值大于3000亿元", "地区生产总值")

    history = client.get("/api/templates/history")
    history.raise_for_status()
    if history.json()["total"] != 3 * len(TEMPLATES):
        raise ValueError("填报历史只应包含成功生成的文件")


def upload_source(client, name, blob):
    response = client.post("/api/documents/upload", files={"files": (name, blob)})
    response.raise_for_status()
    file_id = response.json()["files"][0]["file_id"]
    for _ in range(30):
        response = client.get("/api/documents/list")
        response.raise_for_status()
        state = next(f["parse_status"] for f in response.json()["files"] if f["id"] == file_id)
        if state == "done":
            break
        if state == "error":
            raise RuntimeError("合成 Excel 数据源解析失败")
        time.sleep(0.2)
    else:
        raise RuntimeError("等待测试数据解析超时")

    return file_id


def fill_and_verify(client, template, template_id, file_id, requirement, expected):
    url = f"/api/templates/{template_id}"
    client.put(f"{url}/requirement", json={"user_requirement": requirement}).raise_for_status()
    response = client.post(f"{url}/fill", json={"source_file_ids": [file_id]})
    if isinstance(expected, str):
        if response.status_code != 422 or expected not in response.json().get("detail", ""):
            raise ValueError(f"错误条件未被拦截：{requirement} -> {response.status_code} {response.text}")
        print(f"[PASS] {template.suffix} 拒绝生成：{requirement}")
        return

    response.raise_for_status()
    fill = response.json()
    covered = 1 + sum(any(value is not None for value in col) for col in zip(*expected.values()))
    metrics = (fill["total_rows"], fill["filled_count"], fill["accuracy"])
    if metrics != (len(expected), covered, covered / len(HEADERS)):
        raise ValueError(f"筛选后的统计不符：{metrics}（{requirement}）")
    verify(download(client, fill["task_id"]), template, expected)


def download(client, task_id):
    response = client.get(f"/api/templates/history/{task_id}/download")
    response.raise_for_status()
    return response.content


def main():
    sys.path.insert(0, str(ROOT / "backend"))
    with TemporaryDirectory(prefix="docfusion-fill-") as tmp:
        directory = Path(tmp)
        jieba.dt.tmp_dir = tmp
        password = secrets.token_urlsafe(18)
        os.environ.update(ADMIN_INIT_PASSWORD=password, LLM_API_KEY="", LLM_API_BASE="http://127.0.0.1:1",
                          HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
        import config

        config.DATABASE_URL = f"sqlite:///{(directory / 'test.db').as_posix()}"
        config.UPLOAD_DIR = directory / "uploads"
        config.EXPORT_DIR = directory / "exports"
        config.VECTOR_STORE_DIR = directory / "index"
        for path in (config.UPLOAD_DIR, config.EXPORT_DIR, config.VECTOR_STORE_DIR):
            path.mkdir()

        from main import app, engine

        try:
            with patch("services.llm_service.call_llm_text", side_effect=RuntimeError("离线回归：未启用模型")):
                with TestClient(app) as client:
                    run(client, password)
        finally:
            engine.dispose()


if __name__ == "__main__":
    main()
