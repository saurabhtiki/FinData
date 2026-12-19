from django.contrib.auth.decorators import login_not_required
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_POST

from findata.actions import RowActionError, read_pick, record_result

from .hooks import COMPANIES, SESSION_KEY


@require_POST
def pick_company(request):
    key = request.POST.get("company", "")
    if key in COMPANIES:
        request.session[SESSION_KEY] = key
    else:
        request.session.pop(SESSION_KEY, None)
    return redirect("findata:datasets")


@login_not_required  # a pretend outside API: it checks its own key, not a login
@require_GET
def sample_ledgers(request):
    """A pretend ERP API for trying the API tab: GET /demo/api/ledgers/ (Rows at: data.ledgers)."""
    if request.headers.get("Authorization") != "Bearer demo-key":
        return JsonResponse({"error": "Send the header Authorization: Bearer demo-key"}, status=401)
    ledgers = [
        {"code": "1001", "name": "Cash", "group": {"name": "Current assets"}, "opening": "2500.00"},
        {
            "code": "1002",
            "name": "HDFC Bank",
            "group": {"name": "Current assets"},
            "opening": 150000.5,
        },
        {
            "code": "2001",
            "name": "Sundry creditors",
            "group": {"name": "Liabilities"},
            "opening": 0,
        },
    ]
    return JsonResponse({"status": "ok", "data": {"ledgers": ledgers, "count": len(ledgers)}})


# ---------- a pretend host app for row actions (FINDATA["ROW_ACTIONS"]) ----------

NOTES = "demo_notes"  # kept in the session: the demo has no tables of its own


def note(request):
    """Actions ▾ → Make a note: FinData opens /demo/note/?pick=…; the note saved gives the
    rows a 📌 Note #1 badge. A real host app does the same with its own form and model."""
    token = request.POST.get("pick") or request.GET.get("pick", "")
    try:
        pick = read_pick(request, token)
    except RowActionError as problem:
        return render(request, "demo/note.html", {"problem": str(problem)}, status=403)
    error = ""
    if request.method == "POST":
        text = request.POST.get("text", "").strip()
        if not text:
            error = "Write the note first."
        else:
            notes = request.session.get(NOTES, [])
            number = len(notes) + 1
            source = pick.dataset_name or f"{pick.workspace_name} · {pick.table}"
            notes.append({"text": text, "rows": len(pick.rows), "dataset": source})
            request.session[NOTES] = notes
            try:
                if pick.source == "dataset":  # a workspace's rows are a copy: no badge
                    record_result(
                        request, pick.token, ref=f"Note #{number}", link=f"/demo/note/{number}/"
                    )
            except RowActionError as problem:
                return render(request, "demo/note.html", {"problem": str(problem)}, status=400)
            return redirect("demo_note_detail", number)
    return render(
        request, "demo/note.html", {"pick": pick, "error": error, "shown": pick.rows[:20]}
    )


@require_GET
def note_detail(request, number: int):
    notes = request.session.get(NOTES, [])
    if not 1 <= number <= len(notes):
        return render(
            request, "demo/note.html", {"problem": "That note isn't in this browser."}, status=404
        )
    return render(request, "demo/note.html", {"saved": notes[number - 1], "number": number})
