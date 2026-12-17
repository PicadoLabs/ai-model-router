import pytest

from app.models.schemas import PriorityLevel, RequestAnalysis, TaskType
from app.router.rules_engine import evaluate_routing_rules
from app.storage.models import RoutingRuleRecord


def _make_analysis(
    task_type: TaskType = TaskType.GENERAL_QA,
    complexity: float = 0.5,
    context_size: int = 4096,
) -> RequestAnalysis:
    return RequestAnalysis(
        task_type=task_type,
        complexity=complexity,
        complexity_label=PriorityLevel.MEDIUM,
        reasoning_required=False,
        coding_required=False,
        vision_required=False,
        context_size=context_size,
        latency_priority=PriorityLevel.MEDIUM,
        cost_sensitivity=PriorityLevel.MEDIUM,
        quality_requirement=PriorityLevel.MEDIUM,
        keywords_detected=[],
        analyzer_used="semantic_embedding",
    )


def _make_rule(
    name: str,
    field: str,
    op: str,
    value: str,
    priority: int = 10,
    is_enabled: bool = True,
    action_type: str = "model",
    action_target: str = "target-model",
) -> RoutingRuleRecord:
    return RoutingRuleRecord(
        name=name,
        priority=priority,
        is_enabled=is_enabled,
        condition_field=field,
        condition_operator=op,
        condition_value=value,
        action_type=action_type,
        action_target=action_target,
    )


@pytest.mark.parametrize(
    ("budget", "op", "target", "expected_match"),
    [
        # Boundary: budget == 50.0, target == "50"
        (50.0, "<", "50", False),
        (50.0, "<=", "50", True),
        (50.0, ">", "50", False),
        (50.0, ">=", "50", True),
        (50.0, "==", "50", True),
        (50.0, "!=", "50", False),
        # Below target: budget == 35.0, target == "50"
        (35.0, "<", "50", True),
        (35.0, "<=", "50", True),
        (35.0, ">", "50", False),
        (35.0, ">=", "50", False),
        (35.0, "==", "50", False),
        (35.0, "!=", "50", True),
        # Above target: budget == 75.0, target == "50"
        (75.0, "<", "50", False),
        (75.0, "<=", "50", False),
        (75.0, ">", "50", True),
        (75.0, ">=", "50", True),
        (75.0, "==", "50", False),
        (75.0, "!=", "50", True),
    ],
)
def test_budget_percent_all_operators(budget, op, target, expected_match):
    rule = _make_rule("budget_rule", "budget_percent", op, target, action_target="power-model")
    analysis = _make_analysis()

    action_type, action_target, rule_name = evaluate_routing_rules(
        [rule], analysis, current_budget_percent=budget
    )

    if expected_match:
        assert (action_type, action_target, rule_name) == ("model", "power-model", "budget_rule")
    else:
        assert (action_type, action_target, rule_name) == (None, None, None)


def test_monthly_budget_percent_alias_and_float_equality():
    rule_eq = _make_rule("monthly_eq", "monthly_budget_percent", "==", "42.5", action_target="balanced-model")
    rule_ne = _make_rule("monthly_ne", "monthly_budget_percent", "!=", "42.5", action_target="other-model")
    analysis = _make_analysis()

    assert evaluate_routing_rules([rule_eq], analysis, current_budget_percent=42.5) == (
        "model",
        "balanced-model",
        "monthly_eq",
    )
    assert evaluate_routing_rules([rule_ne], analysis, current_budget_percent=42.5) == (
        None,
        None,
        None,
    )


@pytest.mark.parametrize(
    ("ctx_size", "op", "target", "expected_match"),
    [
        # Boundary: context_size == 8192, target == "8192"
        (8192, "<", "8192", False),
        (8192, "<=", "8192", True),
        (8192, ">", "8192", False),
        (8192, ">=", "8192", True),
        (8192, "==", "8192", True),
        (8192, "!=", "8192", False),
        # Smaller context: 2048 vs "8192"
        (2048, "<", "8192", True),
        (2048, "<=", "8192", True),
        (2048, ">", "8192", False),
        (2048, ">=", "8192", False),
        (2048, "==", "8192", False),
        (2048, "!=", "8192", True),
        # Larger context: 16384 vs "8192"
        (16384, "<", "8192", False),
        (16384, "<=", "8192", False),
        (16384, ">", "8192", True),
        (16384, ">=", "8192", True),
        (16384, "==", "8192", False),
        (16384, "!=", "8192", True),
    ],
)
def test_context_size_all_operators(ctx_size, op, target, expected_match):
    rule = _make_rule("ctx_rule", "context_size", op, target, action_target="long-ctx-model")
    analysis = _make_analysis(context_size=ctx_size)

    result = evaluate_routing_rules([rule], analysis, current_budget_percent=80.0)

    if expected_match:
        assert result == ("model", "long-ctx-model", "ctx_rule")
    else:
        assert result == (None, None, None)


def test_rule_priority_disabled_and_invalid_value():
    disabled_high = _make_rule("disabled", "budget_percent", "<", "50", priority=100, is_enabled=False, action_target="skip")
    invalid_val = _make_rule("bad_num", "budget_percent", "<", "not_a_number", priority=90, action_target="bad")
    low_prio = _make_rule("low", "context_size", "<=", "4096", priority=10, action_target="low-m")
    high_prio = _make_rule("high", "context_size", "<=", "4096", priority=50, action_target="high-m")

    analysis = _make_analysis(context_size=4096)
    result = evaluate_routing_rules(
        [low_prio, disabled_high, invalid_val, high_prio],
        analysis,
        current_budget_percent=20.0,
    )
    assert result == ("model", "high-m", "high")


def test_complexity_not_equal():
    rule_ne = _make_rule("complexity_ne", "complexity", "!=", "0.8", action_target="other-model")
    analysis_diff = _make_analysis(complexity=0.5)
    analysis_same = _make_analysis(complexity=0.8)

    assert evaluate_routing_rules([rule_ne], analysis_diff) == (
        "model",
        "other-model",
        "complexity_ne",
    )
    assert evaluate_routing_rules([rule_ne], analysis_same) == (None, None, None)
