import datetime as dt

import pytest

from cottage import dates
from cottage.dates import filename_date, resolve_capture

D = dt.datetime


@pytest.fixture(autouse=True)
def _utc(monkeypatch):
    monkeypatch.setattr(dates, "QUICKTIME_TZ", dt.timezone.utc)


@pytest.mark.parametrize("name,expected", [
    ("IMG_20150612_101530.jpg", D(2015, 6, 12, 10, 15, 30)),
    ("IMG-20150719-WA0017.jpg", D(2015, 7, 19)),
    ("VID-20160713-WA0000.mp4", D(2016, 7, 13)),
    ("20151231_211508.jpg", D(2015, 12, 31, 21, 15, 8)),
    ("2014-04-15 06.57.23.jpg", D(2014, 4, 15, 6, 57, 23)),
    ("2009-09-10-21h30m50.jpg", D(2009, 9, 10, 21, 30, 50)),
    ("Screenshot_20190101-101010.png", D(2019, 1, 1, 10, 10, 10)),
    ("PXL_20210305_123456789.jpg", D(2021, 3, 5, 12, 34, 56)),
    ("signal-2020-01-01-12-34-56-789.jpg", D(2020, 1, 1, 12, 34, 56)),
    ("WP_20140101_001.jpg", D(2014, 1, 1)),
    ("10092009123.jpg", None),
    ("DSC03635.JPG", None),
    ("IMG_1849.JPG", None),
    ("MVC-014S.JPG", None),
    ("100_1049.JPG", None),
    ("IMG_20151345_101530.jpg", None),      # month 13
    ("IMG_19700101_000000.jpg", None),      # before 1975
    ("IMG_20990101_000000.jpg", None),      # future
])
def test_filename_date(name, expected):
    assert filename_date(name) == expected


def rc(meta=None, relpath=r"x\a.jpg", name="a.jpg", mtime=None, kind="image"):
    mt = int((mtime or D(2020, 5, 5, 8, 0, 0)).timestamp() * 1e9)
    return resolve_capture(meta or {}, relpath, name, mt, kind)


def test_exif_original_wins():
    m = {"DateTimeOriginal": "2015:06:12 14:03:22", "CreateDate": "2016:01:01 00:00:00"}
    assert rc(m, name="IMG_20140101_000000.jpg") == ("2015-06-12 14:03:22", "EXIF")


def test_subseconds_and_tz_stripped():
    assert rc({"DateTimeOriginal": "2015:06:12 14:03:22.45+10:00"}) == ("2015-06-12 14:03:22", "EXIF")


def test_digitized_when_no_original():
    assert rc({"CreateDate": "2012:02:03 04:05:06"}) == ("2012-02-03 04:05:06", "EXIF-digitized")


def test_invalid_exif_zero_date_falls_through():
    assert rc({"DateTimeOriginal": "0000:00:00 00:00:00"}, name="IMG_20150612_101530.jpg") == \
        ("2015-06-12 10:15:30", "filename")


def test_mavica_1999_exif_kept():
    assert rc({"DateTimeOriginal": "1999:12:31 23:59:59"}, name="MVC-014S.JPG") == \
        ("1999-12-31 23:59:59", "EXIF")


@pytest.mark.parametrize("val", ["1980:01:01 00:00:00", "2000:01:01 00:00:05", "1970:01:01 00:00:00",
                                 "1904:01:01 00:00:00", "1974:12:31 23:59:59"])
def test_reset_clock_dates_rejected(val):
    assert rc({"DateTimeOriginal": val}, relpath=r"2011\a.jpg") == ("2011-01-01 00:00:00", "folder")


def test_future_date_rejected():
    assert rc({"DateTimeOriginal": "2999:01:01 00:00:00"}, relpath=r"2011\a.jpg")[1] == "folder"


def test_whatsapp_rule_exif_too_late_uses_filename():
    r = rc({"DateTimeOriginal": "2016:03:01 10:00:00"}, name="IMG-20150719-WA0017.jpg")
    assert r == ("2015-07-19 00:00:00", "filename")


def test_whatsapp_rule_not_triggered_within_30_days_or_earlier():
    assert rc({"DateTimeOriginal": "2015:08:10 10:00:00"}, name="IMG-20150719-WA0017.jpg")[1] == "EXIF"
    assert rc({"DateTimeOriginal": "2014:01:01 10:00:00"}, name="IMG-20150719-WA0017.jpg") == \
        ("2014-01-01 10:00:00", "EXIF")


def test_whatsapp_video_quicktime_too_late():
    r = rc({"CreateDate": "2017:01:01 00:00:00"}, name="VID-20160713-WA0000.mp4", kind="video")
    assert r == ("2016-07-13 00:00:00", "filename")


def test_quicktime_utc_converted_with_configured_tz(monkeypatch):
    monkeypatch.setattr(dates, "QUICKTIME_TZ", dt.timezone(dt.timedelta(hours=10)))
    r = rc({"CreateDate": "2019:05:01 20:00:00"}, name="MOV001.mp4", kind="video")
    assert r == ("2019-05-02 06:00:00", "QuickTime")


def test_quicktime_creationdate_with_offset_is_wall_clock():
    r = rc({"CreationDate": "2019:05:01 14:03:22+10:00", "CreateDate": "2019:05:01 04:03:22"},
           name="IMG_0001.MOV", kind="video")
    assert r == ("2019-05-01 14:03:22", "QuickTime")


@pytest.mark.parametrize("bad", ["1904:01:01 00:00:00", "1970:01:01 00:00:00", "0000:00:00 00:00:00", 0, None])
def test_quicktime_invalid_dates_skipped(bad):
    r = rc({"CreateDate": bad, "MediaCreateDate": bad}, relpath=r"2016\x\v.mp4", name="v.mp4", kind="video")
    assert r == ("2016-01-01 00:00:00", "folder")


def test_filename_before_modify_date():
    r = rc({"ModifyDate": "2020:01:01 00:00:00"}, name="IMG_20150612_101530.jpg")
    assert r == ("2015-06-12 10:15:30", "filename")


def test_modify_date_before_folder():
    r = rc({"ModifyDate": "2013:03:03 03:03:03"}, relpath=r"2011\a.jpg")
    assert r == ("2013-03-03 03:03:03", "EXIF-modified")


def test_year_folder_picks_last_year_segment_and_ignores_non_year():
    r = rc(relpath=r"2012\2014\Trip 2015\a.jpg")
    assert r == ("2014-01-01 00:00:00", "folder")
    assert rc(relpath=r"20145\1234\a.jpg")[1] == "file-mtime"
    assert rc(relpath=r"1950\a.jpg")[1] == "file-mtime"


def test_mtime_fallback():
    r = rc(relpath=r"misc\a.jpg", mtime=D(2020, 5, 5, 8, 0, 0))
    assert r == ("2020-05-05 08:00:00", "file-mtime")


def test_nothing_usable():
    assert resolve_capture({}, "a.jpg", "a.jpg", 0, "image") == (None, "file-mtime")
