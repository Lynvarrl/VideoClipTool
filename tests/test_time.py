"""时间解析 / 格式化单元测试。"""

import pytest

from models import TimeParseError, format_ms_to_time, ms_to_seconds, parse_time_to_ms


class TestParseTime:
    def test_basic_hms(self):
        assert parse_time_to_ms("00:01:02.500") == 62_500
        assert parse_time_to_ms("01:02:03.004") == 3_723_004

    def test_minutes_seconds(self):
        assert parse_time_to_ms("01:30") == 90_000
        assert parse_time_to_ms("2:05") == 125_000

    def test_hours_omitted_leading_zero(self):
        assert parse_time_to_ms("1:2:3") == 3_723_000

    def test_pure_seconds(self):
        assert parse_time_to_ms("95.5") == 95_500
        assert parse_time_to_ms("12") == 12_000
        assert parse_time_to_ms("0") == 0

    def test_partial_millis(self):
        assert parse_time_to_ms("00:00:01.5") == 1_500
        assert parse_time_to_ms("00:00:01.05") == 1_050

    def test_whitespace(self):
        assert parse_time_to_ms("  00:00:02  ") == 2_000

    @pytest.mark.parametrize("bad", [
        "", "  ", "abc", "00:61:00", "00:00:60", "1:2:3:4",
        "00:00:00.1234", "-5", "00:00:-1", None,
    ])
    def test_invalid(self, bad):
        with pytest.raises(TimeParseError):
            parse_time_to_ms(bad)


class TestFormatTime:
    def test_format(self):
        assert format_ms_to_time(3_723_004) == "01:02:03.004"
        assert format_ms_to_time(62_500) == "00:01:02.500"
        assert format_ms_to_time(0) == "00:00:00.000"

    def test_roundtrip(self):
        for ms in (0, 1, 999, 1000, 59_999, 3_600_000, 3_723_004):
            assert parse_time_to_ms(format_ms_to_time(ms)) == ms

    def test_negative_clamped(self):
        assert format_ms_to_time(-5) == "00:00:00.000"


class TestMsToSeconds:
    def test_conversion(self):
        assert ms_to_seconds(1_500) == 1.5
        assert ms_to_seconds(0) == 0.0
