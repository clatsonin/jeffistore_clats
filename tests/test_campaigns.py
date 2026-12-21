"""Campaigns: instruction.md -> call plan, switching campaigns, KPIs, background insights."""
import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from calldoctor import campaigns, checklist, insights, jobs, llm, pipeline, reactions, store, web
from calldoctor.models import JudgeOutput, SuggestOutput

ROOT = Path(__file__).resolve().parent.parent
CALLS = ROOT / "fixtures" / "calls"

FOLLOW_UP = """# Follow-up: website review
Goal: The website is ready. Take change requests and get agreement to a free trial.
Brand: Jeffi Stores

## Call flow
1. **Intro**: Greet, say you're calling from Jeffi Stores about their website. (keywords: vanakkam, jeffi, website)
2. **Review**: Ask if they saw the link on WhatsApp and what they'd change. (keywords: link, whatsapp, maathanum)
3. **Close**: Agree the changes and a free trial start date. (keywords: trial, start, nandri)

## Objections
- Didn't see the link: offer to resend it now. (keywords: paakala, link varala)

## Rules
- Say "Jeffi Stores" in the first 10 seconds.
- Read back every change request before ending.
"""


def _no_claude(*a, **k):
    raise RuntimeError("credit balance is too low")


@pytest.fixture
def client(monkeypatch, tmp_path):
    camp = tmp_path / "campaigns"
    shutil.copytree(ROOT / "campaigns", camp)
    for mod in (checklist, campaigns):
        monkeypatch.setattr(mod, "CAMPAIGNS_DIR", camp)
    monkeypatch.setattr(pipeline, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "db.sqlite")
    monkeypatch.setattr(insights, "INSIGHTS_DIR", tmp_path / "insights")
    monkeypatch.setattr(insights, "AUTO", False)
    monkeypatch.setattr(llm, "judge", lambda *a: JudgeOutput(turns=[], flags=[], checks=[], summary="s"))
    monkeypatch.setattr(llm, "suggest", lambda *a, **k: SuggestOutput(suggestions=[]))
    monkeypatch.setattr(llm, "_cached_parse", _no_claude)
    monkeypatch.setattr(reactions, "_add_llm_insights", lambda tree, cl: None)
    for cid in ["fc_good", "fc_bad", "fc_mixed"]:
        pipeline.analyze_folder(CALLS / cid, log=lambda *_: None)
    return TestClient(web.app)


def test_old_call_types_become_the_website_campaign(client):
    assert {r.campaign for r in web.all_reports()} == {"website_proposal"}   # fixtures still say call_type


def test_outline_plan_without_claude(client):
    r = client.post("/campaigns", data={"name": "Follow-up", "text": FOLLOW_UP}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/plan?msg=outline"
    cid = r.cookies.get("campaign")
    plan = checklist.load_plan(cid)
    assert plan.source == "outline" and plan.name == "Follow-up: website review"
    assert [s.id for s in plan.stages] == ["intro", "review", "close", "objections"]
    assert plan.stages[-1].required is False and plan.stages[-1].reactions[0].label == "Didn't see the link"
    ids = {c.id for c in plan.checks}
    assert {"intro_10s", "reply_latency", "review_done", "handles_objections", "read_back_every_change"} <= ids
    assert next(c for c in plan.checks if c.id == "intro_10s").params["must_mention"] == ["jeffi"]
    page = client.get("/plan", cookies={"campaign": cid}).text
    assert "read from the outline" in page and "Follow-up: website review" in page


def test_claude_plan_and_stale_detection(client, monkeypatch):
    draft = campaigns.PlanDraft(
        name="Follow-up", goal="Free trial agreed.", intro_seconds=10, brand_words=["Jeffi"],
        questions=["What if they want changes we can't make?"],
        stages=[campaigns.DraftStage(id="intro", name="Intro", goal="g", required=True, ordered=True, keywords=["vanakkam"],
                                     reactions=[]),
                campaigns.DraftStage(id="close", name="Close", goal="g", required=True, ordered=True, keywords=["trial"],
                                     reactions=[campaigns.DraftReaction(id="agrees", label="Agrees", keywords=["sari"],
                                                                        outcome="positive")])],
        checks=[campaigns.DraftCheck(id="reads_back", stage="close", description="Reads back changes", guidance="g", weight=15),
                campaigns.DraftCheck(id="reply_latency", stage="overall", description="dup of a rule", guidance="g", weight=5)])
    monkeypatch.setattr(llm, "_cached_parse", lambda *a, **k: draft)
    r = client.post("/campaigns", data={"name": "Follow-up", "text": FOLLOW_UP}, follow_redirects=False)
    cid = r.cookies.get("campaign")
    plan = checklist.load_plan(cid)
    assert plan.source == "ai" and plan.questions and plan.stages[1].reactions[0].outcome == "positive"
    assert sum(c.id == "reply_latency" for c in plan.checks) == 1          # Claude can't redefine measured rules
    assert not campaigns.get(cid).stale
    client.post("/plan/instruction", data={"text": FOLLOW_UP + "\n- New rule.\n", "action": "save"},
                cookies={"campaign": cid})
    assert campaigns.get(cid).stale
    assert "changed since this plan was made" in client.get("/plan", cookies={"campaign": cid}).text
    client.post("/plan/regenerate", cookies={"campaign": cid})
    assert not campaigns.get(cid).stale and checklist.load_plan(cid).version == 2


def test_pages_follow_the_selected_campaign(client):
    cid = client.post("/campaigns", data={"name": "Follow-up", "text": FOLLOW_UP},
                      follow_redirects=False).cookies.get("campaign")
    r = client.post("/campaign", data={"campaign": cid}, headers={"referer": "http://testserver/calls/fc_bad"},
                    follow_redirects=False)
    assert r.headers["location"] == "/calls" and r.cookies.get("campaign") == cid
    client.cookies.clear(); client.cookies.set("campaign", cid)
    assert "fc_bad" not in client.get("/calls").text                       # other campaign's calls
    assert "No calls in this campaign yet" in client.get("/").text
    client.cookies.clear(); client.cookies.set("campaign", "website_proposal")
    assert "/calls/fc_bad" in client.get("/calls").text
    assert client.post("/campaign", data={"campaign": "nope"}).status_code == 404


def test_kpis(client):
    plan = checklist.load_plan("website_proposal")
    k = insights.kpis(web.all_reports("website_proposal"), plan)
    assert k.calls == 3 and k.outcomes == {"positive": 1, "callback": 1, "negative": 1}
    assert round(k.next_step_rate, 2) == 0.67                                # accepted + call later
    assert insights.outcome_of(next(r for r in web.all_reports() if r.call_id == "fc_good"), plan) == "positive"
    funnel = {s.stage_id: s for s in k.funnel}
    assert funnel["intro"].missed == 1 and funnel["pricing"].reached >= 2
    assert funnel["intro"].top_mistake == "Skipped" and funnel["close"].delivered_rate == 1
    assert k.assessed == 3 and k.delivered == 1                               # every required step done well
    assert k.median_monologue > 0 and k.questions_per_call is not None
    assert [v.version for v in k.versions] == ["v" + str(plan.version)]
    html = client.get("/").text
    for text in ["How calls ended", "Call later", "Delivered as planned", "Your plan, step by step",
                 "How the agent talks", "What to change next", "How it's measured"]:
        assert text in html, text


def test_problems_say_what_kind_of_change_fixes_them():
    from calldoctor import issues
    names = issues.names_for([checklist.load_plan("website_proposal")])
    assert issues.change_type("flag:interruption@pitch") == "technical"
    assert issues.change_type("missed:discovery") == "flow"
    assert issues.change_type("reaction:objections/busy") == "instruction"
    assert "skips discovery" in issues.suggestion("missed:discovery", names).lower()
    assert "end-of-speech" in issues.suggestion("flag:interruption@pitch", names)


def test_new_calls_refresh_insights_in_the_background(client, monkeypatch):
    monkeypatch.setattr(insights, "AUTO", True)
    jobs.submit("fc_bad", CALLS / "fc_bad")
    end = time.time() + 60
    while any(j.status in ("queued", "running") for j in jobs.JOBS.values()):
        assert time.time() < end
        time.sleep(0.2)
    assert any(j.kind == "insights" and j.status == "done" for j in jobs.JOBS.values())
    stored, fresh = insights.load("website_proposal", web.all_reports("website_proposal"),
                                  checklist.load_plan("website_proposal"))
    assert fresh and store.list_issues("website_proposal")                 # problems became issues on their own


def test_instruction_format(client):
    text = campaigns.instruction_format()
    o = campaigns.parse_outline(text)
    assert len(o.stages) >= 3 and o.objections and o.rules and o.goal
    assert "INSTRUCTION_FORMAT" not in {c.id for c in campaigns.list_campaigns()}
    assert "Start from the format" in client.get("/campaigns/new").text
    assert client.get("/campaigns/format.md").text == text

def test_dislike_of_ai_voice_is_measured(client):
    from calldoctor.models import CustomerReaction, Turn
    plan = checklist.load_plan("website_proposal")
    assert any(x.id == checklist.AI_DISLIKE_ID for s in plan.stages for x in s.reactions)
    reps = web.all_reports("website_proposal")
    r = reps[0].model_copy(deep=True)
    r.turns = r.turns + [Turn(id="tx", speaker="customer", start=r.turns[-1].end + 1, end=r.turns[-1].end + 3,
                              text="Idhu machine-a pesuradhu? Real person kitta pesanum")]
    assert insights.dislikes_ai(r) and not insights.dislikes_ai(reps[1])
    short = reps[1].model_copy(deep=True)
    short.turns, short.reactions = short.turns[:2], []
    short.audio = short.audio.model_copy(update={"duration": short.turns[-1].end})
    assert insights.hung_up_early(short, plan)
    k = insights.kpis([r, short] + reps[2:], plan)
    assert k.ai_dislike == 1 and k.early_hangups == 1 and k.ai_examples[0][0] == r.call_id
    assert "Put off by the AI voice" in client.get("/").text
    # new campaigns track it too, even without an objections section
    o = campaigns.parse_outline("# X\nGoal: g\n\n## Call flow\n1. **Intro**: hi (keywords: vanakkam)\n")
    p2 = campaigns.plan_from_outline("x", o)
    assert any(x.id == checklist.AI_DISLIKE_ID for s in p2.stages for x in s.reactions)
