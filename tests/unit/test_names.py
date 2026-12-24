import pytest

from receptionist.names import sounds_like


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("Owen Marlow", "owen  MARLOWE"),
        ("Lena Hartley", "Lena Hartly"),
        ("John Smith", "Jon Smyth"),
        ("Philip Clark", "Phillip Clarke"),
        ("José Núñez", "Jose Nunez"),
        ("Mary-Ann Lee", "Mary Ann Lee"),
    ],
)
def test_spellings_of_one_sound_are_the_same_name(one: str, other: str) -> None:
    assert sounds_like(one, other)
    assert sounds_like(other, one)


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("Iris Fenn", "Iris Finn"),
        ("Erin Vale", "Eric Vale"),
        ("Erin Vale", "Aaron Vale"),
        ("Lena Hartley", "Hartley Lena"),
        ("Lena Hartley", "Lena"),
        ("Lena Hartley", "Lena May Hartley"),
        ("Dan Cole", "Dana Cole"),
        ("--", "--"),
    ],
)
def test_names_that_only_resemble_each_other_are_not(one: str, other: str) -> None:
    assert not sounds_like(one, other)
