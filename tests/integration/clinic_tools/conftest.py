"""Fixtures for the clinic tool tests: settings with an access key and a small clinic."""

from datetime import date

import pytest
from pydantic import SecretStr
from sqlalchemy import Engine
from tool_support import DOB, Clinic

from receptionist.config import Settings
from receptionist.db import Patient, Provider, session_scope


@pytest.fixture
def settings() -> Settings:
    return Settings.model_construct(access_key=SecretStr("test-access-key-test-access-key-test"))


@pytest.fixture
def clinic(engine: Engine) -> Clinic:
    with session_scope(engine) as session:
        dentist = Provider(name="Dr. Ada Lowell", role="dentist")
        second = Provider(name="Dr. Ben Okafor", role="dentist")
        hygienist = Provider(name="Casey Hall", role="hygienist")
        patient = Patient(full_name="Jane Doe", date_of_birth=DOB, phone="+1-212-555-0142")
        other = Patient(
            full_name="Omar Reyes", date_of_birth=date(1970, 2, 3), phone="+1-718-555-0110"
        )
        session.add_all([dentist, second, hygienist, patient, other])
        session.flush()
        return Clinic(dentist.id, second.id, hygienist.id, patient.id, other.id)
