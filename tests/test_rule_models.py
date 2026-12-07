"""Phase 17 step 1: Rule, RuleRun and Finding models."""

import pytest
from django.db import IntegrityError, transaction

from findata.models import Dataset, Finding, Rule, RuleRun

pytestmark = pytest.mark.django_db


@pytest.fixture
def sales_dataset():
    return Dataset.objects.create(company_key="acme", name="Sales", table_name="sales")


def make_rule(dataset, name="Cash below zero", kind=Rule.ERROR):
    return Rule.objects.create(
        company_key="acme", dataset=dataset, kind=kind, name=name, sql="SELECT 1"
    )


def test_new_rule_defaults_to_active_auto_run_never_run(sales_dataset):
    rule = make_rule(sales_dataset)
    assert (rule.active, rule.auto_run, rule.last_status) == (True, True, Rule.NEVER)
    assert str(rule) == "Error: Cash below zero"


def test_errors_and_flags_are_kept_apart(sales_dataset):
    make_rule(sales_dataset, "Cash below zero", Rule.ERROR)
    make_rule(sales_dataset, "Top 5 low margin", Rule.FLAG)
    assert Rule.objects.filter(kind=Rule.ERROR).count() == 1
    assert Rule.objects.filter(kind=Rule.FLAG).get().name == "Top 5 low margin"


def test_rule_name_is_unique_per_dataset(sales_dataset):
    make_rule(sales_dataset)
    with pytest.raises(IntegrityError), transaction.atomic():
        make_rule(sales_dataset)


def test_one_finding_per_rule_and_row(sales_dataset):
    rule = make_rule(sales_dataset)
    Finding.objects.create(rule=rule, row_key="INV-1")
    with pytest.raises(IntegrityError), transaction.atomic():
        Finding.objects.create(rule=rule, row_key="INV-1")
    assert Finding.objects.get().status == Finding.OPEN


def test_deleting_a_dataset_removes_its_rules_runs_and_findings(sales_dataset):
    rule = make_rule(sales_dataset)
    Finding.objects.create(rule=rule, row_key="INV-1")
    RuleRun.objects.create(rule=rule)
    sales_dataset.delete()
    assert not (Rule.objects.exists() or Finding.objects.exists() or RuleRun.objects.exists())
