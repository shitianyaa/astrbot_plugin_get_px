from __future__ import annotations

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_get_px.checkin.content import resolve_checkin_content
from astrbot_plugin_get_px.checkin.rules import daily_note, recorded_streak_event
from scripts.generate_checkin_event_matrix import (
    SCENARIOS,
    Scenario,
    make_profile,
    make_record,
)


MATRIX_STREAK_SCENARIOS = {
    "07-streak": "streak",
    "09-birthday-combo": "birthday",
    "10-holiday-combo": "national_day",
    "11-custom-combo": "custom",
    "14-event-collision": "birthday",
}


def test_all_matrix_fixtures_preserve_recorded_streak_event_and_priority():
    assert {
        scenario.slug: scenario
        for scenario in SCENARIOS
        if scenario.streak_event
    }.keys() == MATRIX_STREAK_SCENARIOS.keys()
    for scenario in SCENARIOS:
        record = make_record(scenario)
        if scenario.slug in MATRIX_STREAK_SCENARIOS:
            assert record.note == daily_note(
                record.user_id,
                record.date_key,
                record.streak_days_after,
                milestone=True,
            )
            assert recorded_streak_event(record)
            content = resolve_checkin_content(
                record,
                make_profile(scenario),
                birthday_label=scenario.birthday,
                custom_event_label=scenario.custom_event,
                online_holiday=scenario.online_holiday,
                secondary_event_labels=scenario.secondary_events,
            )
            assert content.event_key == MATRIX_STREAK_SCENARIOS[scenario.slug]
            if scenario.slug != "07-streak":
                assert f"连续签到 {scenario.streak_days} 天" in content.context.secondary_events
        else:
            assert not record.note
            assert not recorded_streak_event(record)


def test_explicit_nonseven_cadence_fixture_is_recorded_without_modulo_inference():
    scenario = Scenario(
        "custom-five-day-cadence",
        "自定义五日连签奖励",
        streak_days=5,
        streak_event=True,
    )
    record = make_record(scenario)
    assert record.note == daily_note(
        record.user_id, record.date_key, 5, milestone=True
    )
    assert recorded_streak_event(record)
    content = resolve_checkin_content(record, make_profile(scenario))
    assert content.event_key == "streak"


def test_quality_probe_uses_ordinary_unmarked_streak_fixture(tmp_path):
    from PIL import Image
    from scripts.probe_checkin_t2i_quality import _render_data

    background = tmp_path / "fixture.png"
    Image.new("RGB", (8, 8), "white").save(background)
    view = _render_data(background)
    assert view["streak_days"] == 5
    assert view["event_label"] == ""
    assert not any(str(badge).startswith("连签") for badge in view["badges"])
