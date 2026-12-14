import inspect
import string
from datetime import date, datetime
from importlib.resources import files

from receptionist.clinic import CLINIC_TZ, load_clinic, parse_clinic
from receptionist.prompts import render_system_prompt

TODAY = date(2026, 12, 11)

SMALL_CLINIC = """
name: Small Smiles
hours:
  monday: {opens: "09:00", closes: "12:30"}
  tuesday: null
  wednesday: null
  thursday: null
  friday: null
  saturday: {opens: "10:00", closes: "13:00"}
  sunday: null
accepted_plans: [Plan A, Plan B]
holidays:
  2026-12-14: Staff Training Day
  2027-06-01: Far Future Day
"""


def test_prompt_contains_hours_and_plans() -> None:
    prompt = render_system_prompt(load_clinic(), today=TODAY)

    for line in (
        "- Monday: 8:00 AM to 5:00 PM",
        "- Thursday: 8:00 AM to 5:00 PM",
        "- Friday: 8:00 AM to 2:00 PM",
        "- Saturday: closed",
        "- Sunday: closed",
    ):
        assert line in prompt
    for plan in load_clinic().accepted_plans:
        assert f"- {plan}" in prompt
    assert "Friday, December 11, 2026" in prompt
    assert "Christmas Day (observed)" not in prompt  # that one is in 2027
    assert "- Friday, December 25, 2026: Christmas Day" in prompt


def test_prompt_is_built_from_the_given_config() -> None:
    prompt = render_system_prompt(parse_clinic(SMALL_CLINIC), today=TODAY)

    assert "- Monday: 9:00 AM to 12:30 PM" in prompt
    assert "- Tuesday: closed" in prompt
    assert "- Saturday: 10:00 AM to 1:00 PM" in prompt
    assert "- Plan A\n- Plan B" in prompt
    assert "Swanvik Dental PPO" not in prompt
    assert "receptionist for Small Smiles" in prompt
    assert "Swanvik" not in prompt
    assert "- Monday, December 14, 2026: Staff Training Day" in prompt
    # Only closures in the coming weeks are listed.
    assert "Far Future Day" not in prompt


def test_prompt_without_upcoming_closures_says_so() -> None:
    prompt = render_system_prompt(parse_clinic(SMALL_CLINIC), today=date(2027, 1, 4))

    assert "No closures in the next 60 days" in prompt


def test_prompt_has_no_user_text_injection_points() -> None:
    # The only inputs are the clinic config and the date: nothing a caller says can reach
    # the system prompt.
    assert list(inspect.signature(render_system_prompt).parameters) == ["clinic", "today"]
    template = string.Template(
        files("receptionist").joinpath("prompts/system.md").read_text(encoding="utf-8")
    )
    assert template.is_valid()
    assert set(template.get_identifiers()) == {
        "clinic_name",
        "today",
        "hours",
        "accepted_plans",
        "closures",
    }

    prompt = render_system_prompt(load_clinic(), today=TODAY)
    assert "$" not in prompt


def test_prompt_states_the_rules_the_tools_rely_on() -> None:
    prompt = render_system_prompt(load_clinic(), today=TODAY)

    for phrase in (
        "full name and date of birth",
        "find_patient",
        "register_patient",
        "caller ID",
        "patient_id",
        "identity_token",
        "confirm_token",
        "check_availability",
        "transfer_to_front_desk",
        "pain, swelling, bleeding or an injury",
        "asks for a person",
        "911",
        "callback number",
        "end_call",
    ):
        assert phrase in prompt


def test_prompt_hands_off_a_change_less_than_24_hours_ahead() -> None:
    prompt = render_system_prompt(load_clinic(), today=TODAY)
    section = prompt.split("# Moving or cancelling", 1)[1].split("\n# ", 1)[0]

    rule = next(line for line in section.splitlines() if "less than 24 hours away" in line)
    assert "move_appointment or cancel_appointment" in rule
    assert "tell the caller" in rule
    assert rule.index("tell the caller") < rule.index("transfer_to_front_desk")
    assert "reason cannot_help" in rule


def test_prompt_says_the_call_has_already_been_greeted() -> None:
    prompt = render_system_prompt(load_clinic(), today=TODAY)

    assert "The call has already greeted the caller" in prompt
    assert "do not greet them again" in prompt


def test_prompt_defaults_to_today_in_clinic_time() -> None:
    prompt = render_system_prompt(load_clinic())

    today = datetime.now(CLINIC_TZ).date()
    assert f"{today:%A, %B} {today.day}, {today.year}" in prompt


def test_prompt_has_the_agent_hand_off_before_announcing_it() -> None:
    """A model that announces the transfer may end its reply there and never call the tool,
    leaving the caller on hold until the silence timer hangs up. The call says the transfer
    line itself when the agent hands off without speaking, so the tool comes first."""
    prompt = render_system_prompt(load_clinic(), today=TODAY)
    section = prompt.split("# Handing over to a person", 1)[1].split("\n# ", 1)[0]

    assert "Call transfer_to_front_desk straight away, before saying anything" in section
    assert "Tell the caller you are connecting them" not in section
    assert "Never say you are transferring or connecting the caller" in section
    assert "in the same reply" in section


def test_prompt_never_lets_the_agent_end_a_reply_on_a_promise() -> None:
    """On live calls the agent said "I'll proceed to book it now" and ended its reply
    without calling book_appointment, so nothing was booked. An announced action is called
    in the same reply, and the caller hears they are booked only from book_appointment's
    summary."""
    prompt = render_system_prompt(load_clinic(), today=TODAY)
    speaking = prompt.split("# How to speak", 1)[1].split("\n# ", 1)[0]
    booking = prompt.split("# Booking", 1)[1].split("\n# ", 1)[0]

    assert "Never end a reply by saying you will do something" in speaking
    assert "call the tool in the same reply" in speaking
    assert "call book_appointment straight away" in booking
    assert "Never say an appointment is booked until book_appointment" in booking
