import json

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from stash_mcp.api import create_api
from stash_mcp.filesystem import FileSystem
from stash_mcp.ui import create_ui_router

SOURCE = """# Keep the author's comments
title: '<em>Research & QA</em>'
team: Platform
sections:
  - name: 'Phase <one>'
    tasks:
      - title: 'Review <b>notes</b>'
        start: "2026-07-01"  # baseline
        duration: 3d
        owner: Kim
      - id: launch
        title: Launch
        start: 2026-07-08
        end: 2026-07-12  # milestone
"""


@pytest.fixture
def chart(tmp_path):
    fs = FileSystem(tmp_path)
    fs.write_file("plan.gantt", SOURCE)
    return fs


def client_for(fs, read_only=False):
    app = create_api(fs)
    app.include_router(create_ui_router(fs, read_only=read_only))
    return TestClient(app)


def test_chart_data_stays_in_text_and_attributes(chart):
    client = client_for(chart)
    response = client.get("/ui/browse/plan.gantt")
    dom = BeautifulSoup(response.text, "html.parser")
    root = dom.select_one("#gantt-root")
    data = json.loads(root["data-chart"])
    assert data["title"] == "<em>Research & QA</em>"
    assert data["sections"][0]["tasks"][0]["title"] == "Review <b>notes</b>"
    assert all("Research & QA" not in script.get_text() for script in dom.find_all("script"))
    assert client.post("/ui/parse-gantt", data={"yaml": SOURCE}).json() == data
    assert client.post("/ui/parse-gantt", data={"yaml": "sections: unexpected"}).status_code == 400


def test_rescheduling_writes_only_changed_date_scalars(chart):
    client = client_for(chart)
    dom = BeautifulSoup(client.get("/ui/browse/plan.gantt").text, "html.parser")
    root = dom.select_one("#gantt-root")
    schedule = {
        "revision": root["data-revision"],
        "changes": [
            {"section": 0, "task": 0, "start": "2026-07-03", "end": "2026-07-06"},
            {"section": 0, "task": 1, "start": "2026-07-09", "end": "2026-07-13"},
        ],
    }
    url = "/ui/gantt-schedule/plan.gantt"
    response = client.put(url, json=schedule)
    assert response.status_code == 200
    assert response.json()["revision"] != schedule["revision"]
    expected = SOURCE.replace("07-01", "07-03").replace("07-08", "07-09").replace("07-12", "07-13")
    assert chart.read_file("plan.gantt") == expected
    assert client.put(url, json=schedule).status_code == 409
    schedule["revision"] = response.json()["revision"]
    schedule["changes"][0]["task"] = 100
    assert client.put(url, json=schedule).status_code == 400
    assert chart.read_file("plan.gantt") == expected


def test_read_only_gantt_has_no_save_path_and_rejects_writes(chart):
    client = client_for(chart, read_only=True)
    dom = BeautifulSoup(client.get("/ui/browse/plan.gantt").text, "html.parser")
    root = dom.select_one("#gantt-root")
    assert "data-save-path" not in root.attrs
    response = client.put("/ui/gantt-schedule/plan.gantt", json={"revision": "", "changes": []})
    assert response.status_code == 403
    assert chart.read_file("plan.gantt") == SOURCE


def test_editing_an_aliased_task_changes_only_the_selected_row(chart):
    source = """sections:
  - name: Work
    tasks:
      - &row {title: Review, start: 2026-07-01, duration: 3d}
      - *row
"""
    chart.write_file("plan.gantt", source)
    client = client_for(chart)
    root = BeautifulSoup(client.get("/ui/browse/plan.gantt").text, "html.parser")
    revision = root.select_one("#gantt-root")["data-revision"]
    response = client.put("/ui/gantt-schedule/plan.gantt", json={
        "revision": revision,
        "changes": [{"section": 0, "task": 1, "start": "2026-07-03", "end": "2026-07-06"}],
    })
    assert response.status_code == 200
    result = client.post("/ui/parse-gantt", data={"yaml": chart.read_file("plan.gantt")})
    tasks = result.json()["sections"][0]["tasks"]
    assert [task["start"] for task in tasks] == ["2026-07-01", "2026-07-03"]
