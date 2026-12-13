"""Phase 34: follow-up columns on periodic reports: defined with the report, never touched by
uploads, carried over to the next date, allotted by rules or by hand, typed on screen."""

import copy
import json
from datetime import date

import pytest
from django.contrib.auth import get_user_model

from findata import definition, follow_ups
from findata import upload as uploads
from findata.models import ALLOTTED_TO, AllotRule, FollowUpLog, Upload

from .conftest import col, define, sql
from .test_periodic import confirm, send, upload_folder  # noqa: F401

pytestmark = pytest.mark.django_db

D = date.fromisoformat


def follow(label, data_type="text", **extra):
    return col(label, data_type, is_follow_up=True, **extra)


# A list with no key (Row ID): Party + Bill no find yesterday's row.
OUTSTANDING = {
    "name": "Outstanding",
    "kind": "snapshot",
    "description": "",
    "has_row_id": True,
    "columns": [
        col("Party", match_on=True),
        col("Bill no", match_on=True),
        col("Area"),
        col("Amount", "decimal"),
        follow("Remarks"),
        follow("Expected date", "date"),
        follow("Expected amount", "decimal"),
        follow("Status", "choice", choices="Promised, Disputed"),
    ],
}
DAY1 = "Party,Bill no,Area,Amount\nABC,INV-1,Pune,100\nXYZ,INV-7,Delhi,50\nXYZ,INV-7,Delhi,60\nLMN,INV-9,Pune,10\nLMN,INV-9,Pune,11\n"
# next day: INV-7 still twice, INV-9 now three times, a new bill
DAY2 = "Party,Bill no,Area,Amount\nabc,inv-1,Pune,100\nXYZ,INV-7,Delhi,50\nXYZ,INV-7,Delhi,60\nLMN,INV-9,Pune,10\nLMN,INV-9,Pune,11\nLMN,INV-9,Pune,12\nNEW,INV-20,Pune,5\n"


def make_user(name, staff=False):
    return get_user_model().objects.create_user(name, password="x", is_staff=staff)


@pytest.fixture
def report(db):
    return define("acme", copy.deepcopy(OUTSTANDING))


def load(client, dataset, text, day):
    upload, response = send(client, dataset, text, as_of=day)
    assert response.status_code == 302, response.content
    confirm(client, upload)
    upload.refresh_from_db()
    assert upload.status == Upload.DONE, upload.problems
    return upload


def rows(day, *names):
    names = names or ("party", "bill_no", "remarks", "_owner", "_recheck")
    return sql(
        f"SELECT {', '.join(names)} FROM co_acme.outstanding WHERE _as_of_date = %s "
        "ORDER BY row_id",
        [day],
    )


def type_on(dataset, day, party, values, person="", manager=True, nth=0):
    found = follow_ups.rows_on(dataset, D(day)).filter(party__iexact=party).order_by("row_id")
    row = list(found)[nth]
    from findata import browse

    key = browse.row_key(dataset, row)
    return follow_ups.save_row(dataset, key, values, person, manager, "tester"), key


# ---------- definition ----------


def test_follow_ups_make_allotted_to_and_system_columns(report):
    columns = {c.name: c for c in report.columns.all()}
    assert columns[ALLOTTED_TO].is_follow_up and columns["status"].choices == ["Promised", "Disputed"]
    assert columns["status"].data_type == "text"
    table = {
        name for (name,) in sql(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'co_acme' "
            "AND table_name = 'outstanding'"
        )
    }  # fmt: skip
    assert {"remarks", "allotted_to", "_owner", "_owner_by_hand", "_recheck"} <= table
    payload = definition.payload_of(report)  # the editor never shows Allotted to
    assert ALLOTTED_TO not in [c["name"] for c in payload["columns"]]
    assert next(c for c in payload["columns"] if c["name"] == "status")["data_type"] == "choice"


def test_saving_the_definition_again_keeps_allotted_to(report):
    allotted = report.columns.get(name=ALLOTTED_TO)
    checked = definition.check("acme", definition.payload_of(report), report)
    assert checked.ok, (checked.form_errors, checked.row_errors)
    definition.save("acme", checked, report)
    assert report.columns.get(name=ALLOTTED_TO).id == allotted.id


@pytest.mark.parametrize(
    "change, problem",
    [
        (lambda p: p.update(kind="master"), "only for periodic reports"),
        (lambda p: p["columns"][4].update(is_key=True), "can't be Key"),
        (lambda p: p["columns"][7].update(choices=""), "Type the choices"),
        (lambda p: [c.update(match_on=False) for c in p["columns"]], "Tick Match on"),
        (lambda p: p["columns"].append(col("Allotted to")), "kept for FinData"),
    ],
)
def test_definition_problems(db, change, problem):
    payload = copy.deepcopy(OUTSTANDING)
    change(payload)
    checked = definition.check("acme", payload)
    found = checked.form_errors + [e for errors in checked.row_errors.values() for e in errors]
    assert any(problem in text for text in found), found


# ---------- uploads leave them alone ----------


def test_mapping_and_template_leave_follow_ups_out(acme, report):
    from findata import mapping, template_file

    assert "remarks" not in [name for name, _, _ in mapping.targets(report)]
    assert b"Remarks" not in template_file.build_template(report)


def test_preview_page_opens_on_a_report_with_follow_ups(acme, report):
    upload, response = send(acme, report, DAY1, as_of="2026-12-12")
    assert response.status_code == 302, response.content
    page = acme.get(f"/findata/uploads/{upload.id}/")
    assert page.status_code == 200
    assert b"INV-7" in page.content and b"Remarks" not in page.content


def test_reupload_keeps_values_on_a_keyed_report(acme, db):
    payload = copy.deepcopy(OUTSTANDING)
    payload.update(name="Keyed", has_row_id=False)
    payload["columns"][1].update(is_key=True, match_on=False)
    payload["columns"][0].update(match_on=False)
    keyed = define("acme", payload)
    load(acme, keyed, "Party,Bill no,Area,Amount\nABC,INV-1,Pune,100\n", "2026-12-12")
    row = follow_ups.rows_on(keyed, D("2026-12-12")).get()
    from findata import browse

    follow_ups.save_row(keyed, browse.row_key(keyed, row), {"remarks": "call Monday"}, "", True, "t")
    load(acme, keyed, "Party,Bill no,Area,Amount\nABC,INV-1,Pune,90\n", "2026-12-12")
    assert sql("SELECT amount::text, remarks FROM co_acme.keyed") == [("90.00", "call Monday")]


# ---------- carry over ----------


def test_values_carry_over_by_match_columns_and_order(acme, report):
    load(acme, report, DAY1, "2026-12-12")
    type_on(report, "2026-12-12", "ABC", {"remarks": "GST credit", "expected_date": D("2026-12-20")})
    type_on(report, "2026-12-12", "XYZ", {"remarks": "first"}, nth=0)
    type_on(report, "2026-12-12", "XYZ", {"remarks": "second"}, nth=1)
    type_on(report, "2026-12-12", "LMN", {"remarks": "lmn"}, nth=0)
    load(acme, report, DAY2, "2026-12-13")
    assert rows("2026-12-13", "party", "remarks", "expected_date", "_recheck") == [
        ("abc", "GST credit", D("2026-12-20"), None),  # capitals ignored
        ("XYZ", "first", None, None),  # look-alikes: 1st -> 1st
        ("XYZ", "second", None, None),
        ("LMN", None, None, True),  # 2 rows became 3: blank, please re-check
        ("LMN", None, None, True),
        ("LMN", None, None, True),
        ("NEW", None, None, None),
    ]
    assert rows("2026-12-12", "remarks")[0] == ("GST credit",)  # the old date keeps its own


def test_same_date_uploaded_again_keeps_typed_values(acme, report):
    load(acme, report, DAY1, "2026-12-12")
    type_on(report, "2026-12-12", "ABC", {"remarks": "typed"})
    load(acme, report, DAY1, "2026-12-12")  # Row ID: the date's rows are replaced
    assert rows("2026-12-12", "party", "remarks")[0] == ("ABC", "typed")


# ---------- allot ----------


def test_rules_allot_first_match_and_hand_allotted_rows_stay(acme, report):
    ravi, priya = make_user("ravi"), make_user("priya")
    load(acme, report, DAY1, "2026-12-12")
    pune = [{"column": "Area", "op": "in", "values": ["Pune"]}]
    follow_ups.save_rule(report, pune, (str(ravi.pk), "Ravi"), "boss")
    lmn = [{"column": "Party", "op": "in", "values": ["LMN"]}]
    follow_ups.save_rule(report, lmn, (str(priya.pk), "Priya"), "boss")
    assert [r[0] for r in rows("2026-12-12", "allotted_to")] == ["Ravi", None, None, "Ravi", "Ravi"]
    rule = AllotRule.objects.get(person_name="Priya")
    follow_ups.move_rule(rule, -1, "boss")  # now Priya's rule wins for LMN
    assert [r[0] for r in rows("2026-12-12", "allotted_to")][3:] == ["Priya", "Priya"]
    # XYZ by hand to Priya: kept over the rules, and on the next date too
    from findata import browse

    xyz = follow_ups.rows_on(report, D("2026-12-12")).filter(party="XYZ")
    follow_ups.allot(report, [browse.row_key(report, r) for r in xyz], (str(priya.pk), "Priya"), "b")
    follow_ups.save_rule(report, [{"column": "Area", "op": "in", "values": ["Delhi"]}],
                         (str(ravi.pk), "Ravi"), "boss")  # fmt: skip
    assert [r[0] for r in rows("2026-12-12", "allotted_to")][1:3] == ["Priya", "Priya"]
    load(acme, report, DAY2, "2026-12-13")
    assert [r[0] for r in rows("2026-12-13", "allotted_to")] == [
        "Ravi", "Priya", "Priya", "Priya", "Priya", "Priya", "Ravi",
    ]  # fmt: skip
    assert FollowUpLog.objects.filter(column="Allotted to").count() == 2


def test_a_rule_on_a_gone_column_is_skipped(acme, report):
    load(acme, report, DAY1, "2026-12-12")
    rule = AllotRule.objects.create(
        dataset=report, filters=[{"column": "Region", "op": "in", "values": ["X"]}],
        person_id="1", person_name="Ravi",
    )  # fmt: skip
    assert "Region" in follow_ups.rule_problem(rule)
    follow_ups.apply_rules(report)  # no error


# ---------- typing on screen ----------


def test_people_see_and_save_only_their_own_rows_on_the_latest_date(acme, report):
    ravi = make_user("ravi")
    make_user("priya")  # a second person, who must not see Ravi's rows
    load(acme, report, DAY1, "2026-12-12")
    follow_ups.save_rule(report, [{"column": "Area", "op": "in", "values": ["Pune"]}],
                         (str(ravi.pk), "Ravi"), "boss")  # fmt: skip
    acme.force_login(ravi)
    page = acme.get(f"/findata/{report.id}/follow-ups/")
    assert page.status_code == 200
    shown = {row.party for row in page.context["table"].page}
    assert shown == {"ABC", "LMN"}
    ravi_row = next(r for r in page.context["table"].page if r.party == "ABC")
    answer = acme.post(
        f"/findata/{report.id}/follow-ups/save/",
        {"key": ravi_row.key_json, "fu_remarks": "Paying Friday", "fu_expected_amount": "1,500.50",
         "fu_status": "promised"},
        HTTP_HX_REQUEST="true",
    )  # fmt: skip
    assert "Saved" in answer.content.decode()
    assert rows("2026-12-12", "remarks", "expected_amount::text", "status")[0] == (
        "Paying Friday", "1500.50", "Promised",
    )  # fmt: skip
    bad = acme.post(f"/findata/{report.id}/follow-ups/save/",
                    {"key": ravi_row.key_json, "fu_status": "Maybe"}, HTTP_HX_REQUEST="true")  # fmt: skip
    assert "Pick one of: Promised, Disputed" in bad.content.decode()
    with pytest.raises(follow_ups.FollowUpRefused, match="not to you"):
        type_on(report, "2026-12-12", "XYZ", {"remarks": "x"}, person=str(ravi.pk), manager=False)
    assert acme.get(f"/findata/{report.id}/follow-ups/allot/").status_code == 403
    load(acme, report, DAY2, "2026-12-13")  # 12-12 is history now
    with pytest.raises(follow_ups.FollowUpRefused, match="latest date"):
        follow_ups.save_row(report, json.loads(ravi_row.key_json), {"remarks": "late"}, str(ravi.pk), False, "r")
    history = FollowUpLog.objects.filter(dataset=report).order_by("id")
    assert [(h.column, h.old, h.new, h.by) for h in history] == [
        ("Remarks", "", "Paying Friday", "ravi"),
        ("Expected amount", "", "1500.50", "ravi"),
        ("Status", "", "Promised", "ravi"),
    ]


def test_manager_pages_and_allot_by_filter(acme, report):
    boss, ravi = make_user("boss", staff=True), make_user("ravi")
    load(acme, report, DAY1, "2026-12-12")
    acme.force_login(boss)
    assert acme.get("/findata/follow-ups/").status_code == 200
    page = acme.get(f"/findata/{report.id}/follow-ups/allot/?filter:allot:0:column=Area"
                    "&filter:allot:0:op=in&filter:allot:0:value=Pune")  # fmt: skip
    assert page.status_code == 200 and page.context["table"].page.paginator.count == 3
    acme.post(
        f"/findata/{report.id}/follow-ups/allot/",
        {"action": "rule", "person": str(ravi.pk), "filter:allot:0:column": "Area",
         "filter:allot:0:op": "in", "filter:allot:0:value": "Pune"},
    )  # fmt: skip
    assert AllotRule.objects.filter(dataset=report).count() == 1
    acme.post(
        f"/findata/{report.id}/follow-ups/allot/",
        {"action": "all", "person": str(ravi.pk), "only": "free"},
    )
    assert {r[0] for r in rows("2026-12-12", "allotted_to")} == {"ravi"}
    assert acme.get(f"/findata/{report.id}/follow-ups/?show=recheck").status_code == 200


def test_undo_warns_of_typed_values_and_keeps_them_on_changed_rows(acme, report):
    load(acme, report, DAY1, "2026-12-12")
    upload = load(acme, report, DAY2, "2026-12-13")
    type_on(report, "2026-12-13", "NEW", {"remarks": "typed after"})
    assert follow_ups.typed_since(Upload.objects.get(pk=upload.pk)) == 1
    page = acme.get(f"/findata/uploads/{upload.id}/undo/")
    assert "follow-up values typed since" in page.content.decode()
    uploads.undo(Upload.objects.get(pk=upload.pk), "tester")
    assert rows("2026-12-13") == []


def test_hooks_decide_people_and_managers(settings, rf):
    settings.FINDATA = {
        **settings.FINDATA,
        "FOLLOW_UP_PEOPLE": lambda request: [(12, "Ravi")],
        "FOLLOW_UP_MANAGER": lambda request: 1 / 0,
    }
    request = rf.get("/")
    assert follow_ups.people(request) == [("12", "Ravi")]
    assert follow_ups.is_manager(request) is False  # a failing hook: no manager rights


# ---------- code review fixes ----------


def test_a_cleared_remark_stays_cleared_when_the_row_changes(acme, report):
    load(acme, report, DAY1, "2026-12-12")
    type_on(report, "2026-12-12", "ABC", {"remarks": "waiting"})
    load(acme, report, DAY2, "2026-12-13")
    type_on(report, "2026-12-13", "abc", {"remarks": None})  # paid: cleared on purpose
    # 13-12 again: the rows are re-added, but INV-1 was blank on purpose on this date
    load(acme, report, DAY2, "2026-12-13")
    assert rows("2026-12-13", "party", "remarks")[0] == ("abc", None)


def test_a_date_uploaded_again_also_takes_the_last_dates_values_for_new_rows(acme, report):
    load(acme, report, DAY1, "2026-12-12")
    type_on(report, "2026-12-12", "ABC", {"remarks": "from 12-12"})
    load(acme, report, "Party,Bill no,Area,Amount\nNEW,INV-20,Pune,5\n", "2026-12-13")
    load(acme, report, DAY2, "2026-12-13")  # NEW is removed and added again; ABC is new here
    assert rows("2026-12-13", "party", "remarks")[0] == ("abc", "from 12-12")


def test_rules_cant_filter_on_follow_up_columns(acme, report):
    load(acme, report, DAY1, "2026-12-12")
    for column in ("Allotted to", "Remarks"):
        with pytest.raises(follow_ups.UploadRejected, match="own columns"):
            follow_ups.save_rule(report, [{"column": column, "op": "empty", "values": []}],
                                 ("1", "Ravi"), "boss")  # fmt: skip


def test_removing_every_follow_up_drops_who_had_which_row(acme, report):
    load(acme, report, DAY1, "2026-12-12")
    payload = definition.payload_of(report)
    payload["columns"] = [c for c in payload["columns"] if not c["is_follow_up"]]
    checked = definition.check("acme", payload, report)
    assert checked.ok, (checked.form_errors, checked.row_errors)
    definition.save("acme", checked, report)
    names = {
        name for (name,) in sql(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'co_acme' "
            "AND table_name = 'outstanding'"
        )
    }  # fmt: skip
    assert not names & {"_owner", "_owner_by_hand", "_recheck", "allotted_to", "remarks"}


def test_an_old_data_column_called_allotted_to_is_fine_without_follow_ups(db):
    payload = {"name": "Old", "kind": "snapshot", "description": "",
               "columns": [col("Party", is_key=True), col("Allotted to")]}  # fmt: skip
    assert definition.check("acme", payload).ok


def test_undo_does_not_count_values_only_carried_over(acme, report):
    load(acme, report, DAY1, "2026-12-12")
    type_on(report, "2026-12-12", "ABC", {"remarks": "typed on 12-12"})
    upload = load(acme, report, DAY2, "2026-12-13")  # ABC's remark is carried over
    assert follow_ups.typed_since(Upload.objects.get(pk=upload.pk)) == 0
