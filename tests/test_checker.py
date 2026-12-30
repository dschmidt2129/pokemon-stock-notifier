import pytest

from checker import default_user_agent


@pytest.mark.parametrize(
    "platform, expected",
    [
        ("win32", "Windows NT 10.0"),
        ("darwin", "Macintosh"),
        ("linux", "X11; Linux"),
        ("freebsd14", "X11; Linux"),  # unknown OS: a common desktop value
    ],
)
def test_default_user_agent_matches_the_os(platform, expected):
    assert expected in default_user_agent(platform)
