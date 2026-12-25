"""The Design page: questions and comparison change nothing, choosing and placing go through the same operations as the CLI."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from test_web import Fake, get, post, served  # noqa: E402,F401


def test_questions_comparison_choice_and_placing_a_server(served) -> None:
    web, port = served
    code, body, _ = get(port, "/design")
    assert code == 200 and 'data-testid="design-questions"' in body and 'data-testid="design-small"' in body and "not yet confirmed" not in body
    before = web.read(lambda e: e.state())
    code, body, _ = get(port, "/design?goal=multi-region&regions=eu:frankfurt,amsterdam,paris")
    assert 'data-testid="design-multi-region"' in body and 'data-testid="design-many-domains"' in body
    assert web.read(lambda e: e.state()) == before and web.read(lambda e: e.design_ops().load()) is None

    assert post(port, "/design/choose", {"csrf": web.csrf, "design": "small"})[0] == 303
    code, body, _ = get(port, "/design")
    assert 'data-testid="place-map"' in body and 'data-testid="place-control-frankfurt-1"' in body and 'data-testid="stage-1"' in body
    assert post(port, "/design/choose", {"csrf": web.csrf, "design": "multi-region"})[0] == 400  # replacing needs the word
    assert post(port, "/design/skip", {"csrf": web.csrf, "place": "monitoring-frankfurt-1"})[0] == 303
    assert web.read(lambda e: e.design_ops().status())["places"][-1]["state"] == "skipped"

    server = {"csrf": web.csrf, "name": "pop-ams", "address": "192.0.2.21", "location": "amsterdam", "region": "eu", "ssh_user": "root", "ssh_port": "22", "read": "1"}
    code, body, _ = post(port, "/design/propose", server)
    assert code == 200 and 'data-testid="proposal"' in body and "dns-edge-amsterdam-1" in body
    assert "pop-ams" not in web.read(lambda e: e.state())["nodes"]
    code = post(port, "/design/assign", {**server, "place": "dns-edge-amsterdam-1"})[0]
    assert code == 303
    state = web.read(lambda e: e.state())
    assert state["nodes"]["pop-ams"]["location"] == "amsterdam"
    assert not [c for c in Fake.ran if " up " in c]
    assert post(port, "/design/remove", {"csrf": web.csrf})[0] == 400
    assert post(port, "/design/remove", {"csrf": web.csrf, "confirm": "REMOVE"})[0] == 303
    assert "pop-ams" in web.read(lambda e: e.state())["nodes"]


def test_a_bad_answer_is_reported_and_a_post_needs_the_token(served) -> None:
    web, port = served
    code, body, _ = get(port, "/design?goal=many-domains&regions=eu:frankfurt")
    assert code == 200 and "needs at least 3 cities" in body
    code, body, _ = get(port, "/design?peak_rps=lots")
    assert code == 200 and "must be a number" in body
    assert post(port, "/design/choose", {"design": "small"})[0] == 400
