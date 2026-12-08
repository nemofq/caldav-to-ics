"""Tests for api/sync.py: the sync window, cancelled-occurrence folding, VTIMEZONEs and ICS building."""
import inspect
import logging
import typing
from datetime import date, datetime, timedelta, timezone

import pytest
from icalendar import Calendar
from vercel.blob.sync import put_blob as real_put_blob

import sync
from conftest import FAKE_ENV, FAKE_ICS_URL


def vevents(calendar):
    return [c for c in calendar.subcomponents if c.name == "VEVENT"]


def vtimezone_ids(calendar):
    return [str(c["TZID"]) for c in calendar.subcomponents if c.name == "VTIMEZONE"]


def combined(*ics_documents):
    """Build a calendar the way sync does: VEVENTs only, from several documents."""
    calendar = Calendar()
    for document in ics_documents:
        for component in Calendar.from_ical(document).walk("VEVENT"):
            calendar.add_component(component)
    return calendar


def uploaded_calendar(uploads):
    assert len(uploads) == 1
    return Calendar.from_ical(uploads[0]["data"])


# --- fold_cancelled_overrides -------------------------------------------------


class TestFoldCancelledOverrides:
    def test_cancelled_override_becomes_exdate_on_master(self, fixture_ics):
        calendar = combined(fixture_ics("recurring_with_overrides.ics"))

        assert sync.fold_cancelled_overrides(calendar) == 1

        master = next(e for e in vevents(calendar) if "RECURRENCE-ID" not in e)
        exdates = [d.dt for d in master["EXDATE"].dts]
        assert len(exdates) == 1
        assert exdates[0].isoformat() == "2026-10-12T10:00:00+08:00"
        assert str(exdates[0].tzinfo) == "Asia/Shanghai"
        assert b"EXDATE;TZID=Asia/Shanghai:20261012T100000" in calendar.to_ical()

    def test_cancelled_override_is_removed(self, fixture_ics):
        calendar = combined(fixture_ics("recurring_with_overrides.ics"))

        sync.fold_cancelled_overrides(calendar)

        statuses = [str(e.get("STATUS", "")) for e in vevents(calendar)]
        assert "CANCELLED" not in statuses
        assert len(vevents(calendar)) == 2

    def test_rescheduled_override_is_kept(self, fixture_ics):
        calendar = combined(fixture_ics("recurring_with_overrides.ics"))

        sync.fold_cancelled_overrides(calendar)

        overrides = [e for e in vevents(calendar) if "RECURRENCE-ID" in e]
        assert len(overrides) == 1
        assert str(overrides[0]["SUMMARY"]) == "Weekly standup (moved)"

    def test_all_day_override_folds_into_date_exdate(self, fixture_ics):
        calendar = combined(fixture_ics("all_day_recurring.ics"))

        assert sync.fold_cancelled_overrides(calendar) == 1

        (master,) = vevents(calendar)
        assert [d.dt for d in master["EXDATE"].dts] == [date(2026, 11, 1)]
        assert b"EXDATE;VALUE=DATE:20261101" in calendar.to_ical()

    def test_cancelled_override_without_master_is_left_alone(self, fixture_ics):
        calendar = combined(fixture_ics("recurring_with_overrides.ics"))
        master = next(e for e in vevents(calendar) if "RECURRENCE-ID" not in e)
        calendar.subcomponents.remove(master)

        assert sync.fold_cancelled_overrides(calendar) == 0
        assert len(vevents(calendar)) == 2

    def test_status_match_is_case_insensitive(self, fixture_ics):
        document = fixture_ics("recurring_with_overrides.ics").replace(
            b"STATUS:CANCELLED", b"STATUS:cancelled"
        )
        calendar = combined(document)

        assert sync.fold_cancelled_overrides(calendar) == 1

    def test_cancelled_single_event_is_not_touched(self, fixture_ics):
        document = fixture_ics("utc_event.ics").replace(
            b"SUMMARY:UTC event", b"SUMMARY:UTC event\r\nSTATUS:CANCELLED"
        )
        calendar = combined(document)

        assert sync.fold_cancelled_overrides(calendar) == 0
        assert len(vevents(calendar)) == 1

    def test_overrides_only_fold_into_their_own_uid(self, fixture_ics):
        calendar = combined(
            fixture_ics("recurring_with_overrides.ics"),
            fixture_ics("all_day_recurring.ics"),
        )

        assert sync.fold_cancelled_overrides(calendar) == 2

        masters = {
            str(e["UID"]): e for e in vevents(calendar) if "RECURRENCE-ID" not in e
        }
        assert len(masters["weekly-standup@example.invalid"]["EXDATE"].dts) == 1
        assert len(masters["monthly-review@example.invalid"]["EXDATE"].dts) == 1


# --- sync_caldav_to_blob: ICS building ---------------------------------------


class TestSyncBuildsIcs:
    def test_combines_events_from_every_calendar(
        self, caldav_server, fake_calendar, fake_object, fixture_ics, uploads
    ):
        caldav_server.calendars_list = [
            fake_calendar("Work", [fake_object(fixture_ics("recurring_with_overrides.ics"))]),
            fake_calendar("Personal", [fake_object(fixture_ics("utc_event.ics"))]),
        ]

        result = sync.sync_caldav_to_blob()

        # 3 VEVENTs + 1 VEVENT, minus the folded cancelled override
        assert result == {
            "status": "success",
            "message": "Successfully synchronized 3 events from 2 calendars",
        }
        uids = sorted(str(e["UID"]) for e in vevents(uploaded_calendar(uploads)))
        assert uids == [
            "utc-event@example.invalid",
            "weekly-standup@example.invalid",
            "weekly-standup@example.invalid",
        ]

    def test_connects_with_configured_credentials(self, caldav_server, fake_env):
        sync.sync_caldav_to_blob()

        assert caldav_server.connections == [
            {
                "url": fake_env["CALDAV_URL"],
                "username": fake_env["CALDAV_USERNAME"],
                "password": fake_env["CALDAV_PASSWORD"],
            }
        ]

    def test_sets_calendar_properties(self, uploads):
        sync.sync_caldav_to_blob()

        calendar = uploaded_calendar(uploads)
        assert str(calendar["PRODID"]) == "-//CalDAV to ICS//EN"
        assert str(calendar["VERSION"]) == "2.0"
        assert str(calendar["CALSCALE"]) == "GREGORIAN"
        assert str(calendar["METHOD"]) == "PUBLISH"

    def test_only_vevents_are_copied(
        self, caldav_server, fake_calendar, fake_object, fixture_ics, uploads
    ):
        caldav_server.calendars_list = [
            fake_calendar(
                "Mixed",
                [
                    fake_object(fixture_ics("todo.ics")),
                    fake_object(fixture_ics("utc_event.ics")),
                ],
            )
        ]

        result = sync.sync_caldav_to_blob()

        calendar = uploaded_calendar(uploads)
        assert [c.name for c in calendar.subcomponents] == ["VEVENT"]
        assert result["message"] == "Successfully synchronized 1 events from 1 calendars"

    def test_loads_lazy_objects_and_skips_ghosts(
        self, caldav_server, fake_calendar, fake_object, fixture_ics, uploads
    ):
        lazy = fake_object(fixture_ics("utc_event.ics"), lazy=True)
        ghost = fake_object(fixture_ics("new_york_event.ics"), lazy=True,
                            load_error=Exception("404 Not Found"))
        empty = fake_object(b"", lazy=True)
        caldav_server.calendars_list = [fake_calendar("Work", [lazy, ghost, empty])]

        result = sync.sync_caldav_to_blob()

        assert lazy.loaded and ghost.loaded and empty.loaded
        uids = [str(e["UID"]) for e in vevents(uploaded_calendar(uploads))]
        assert uids == ["utc-event@example.invalid"]
        assert result["message"] == "Successfully synchronized 1 events from 1 calendars"

    def test_already_loaded_objects_are_not_reloaded(
        self, caldav_server, fake_calendar, fake_object, fixture_ics
    ):
        loaded = fake_object(fixture_ics("utc_event.ics"))
        caldav_server.calendars_list = [fake_calendar("Work", [loaded])]

        sync.sync_caldav_to_blob()

        assert not loaded.loaded

    def test_failing_calendar_does_not_abort_sync(
        self, caldav_server, fake_calendar, fake_object, fixture_ics, uploads, capsys
    ):
        caldav_server.calendars_list = [
            fake_calendar("Broken", error=Exception("REPORT not supported")),
            fake_calendar("Work", [fake_object(fixture_ics("utc_event.ics"))]),
        ]

        result = sync.sync_caldav_to_blob()

        assert "Error processing calendar Broken: REPORT not supported" in capsys.readouterr().err
        assert len(vevents(uploaded_calendar(uploads))) == 1
        assert result["message"] == "Successfully synchronized 1 events from 2 calendars"
        assert result["skipped_calendars"] == 1

    def test_every_calendar_failing_raises_without_uploading(
        self, caldav_server, fake_calendar, uploads
    ):
        caldav_server.calendars_list = [
            fake_calendar("Work", error=TimeoutError("read timed out")),
            fake_calendar("Home", error=TimeoutError("read timed out")),
        ]

        with pytest.raises(RuntimeError, match=r"All 2 calendars failed to load \(TimeoutError\)"):
            sync.sync_caldav_to_blob()

        assert uploads == []

    def test_empty_server_still_uploads_a_valid_calendar(self, uploads):
        result = sync.sync_caldav_to_blob()

        assert vevents(uploaded_calendar(uploads)) == []
        assert result["message"] == "Successfully synchronized 0 events from 0 calendars"

    def test_published_ics_contains_the_exdate(
        self, caldav_server, fake_calendar, fake_object, fixture_ics, uploads
    ):
        caldav_server.calendars_list = [
            fake_calendar("Work", [fake_object(fixture_ics("recurring_with_overrides.ics"))])
        ]

        sync.sync_caldav_to_blob()

        assert b"EXDATE;TZID=Asia/Shanghai:20261012T100000" in uploads[0]["data"]
        assert b"STATUS:CANCELLED" not in uploads[0]["data"]


# --- sync_caldav_to_blob: the sync window ------------------------------------


class TestSyncWindow:
    def searched_window(self, caldav_server, fake_calendar):
        calendar = fake_calendar("Work")
        caldav_server.calendars_list = [calendar]

        before = datetime.now(timezone.utc)
        sync.sync_caldav_to_blob()
        after = datetime.now(timezone.utc)

        (search,) = calendar.searches
        return search, before, after

    def test_defaults_to_30_days_back_and_90_days_ahead(self, caldav_server, fake_calendar):
        search, before, after = self.searched_window(caldav_server, fake_calendar)

        assert sync.DEFAULT_DAYS_BACK == 30
        assert sync.DEFAULT_DAYS_AHEAD == 90
        assert before - timedelta(days=30) <= search["start"] <= after - timedelta(days=30)
        assert before + timedelta(days=90) <= search["end"] <= after + timedelta(days=90)
        assert search["end"] - search["start"] == timedelta(days=120)

    def test_window_is_timezone_aware_utc(self, caldav_server, fake_calendar):
        search, _, _ = self.searched_window(caldav_server, fake_calendar)

        assert search["start"].utcoffset() == timedelta(0)
        assert search["end"].utcoffset() == timedelta(0)

    def test_searches_for_events_only_with_nothing_else_set(self, caldav_server, fake_calendar):
        search, _, _ = self.searched_window(caldav_server, fake_calendar)

        # No expand: a recurring event must come back as one object, rule included
        assert sorted(search) == ["end", "event", "start"]
        assert search["event"] is True

    def test_environment_overrides_the_window(self, monkeypatch, caldav_server, fake_calendar):
        monkeypatch.setenv("SYNC_DAYS_BACK", "7")
        monkeypatch.setenv("SYNC_DAYS_AHEAD", " 365 ")

        search, before, after = self.searched_window(caldav_server, fake_calendar)

        assert before - timedelta(days=7) <= search["start"] <= after - timedelta(days=7)
        assert search["end"] - search["start"] == timedelta(days=372)

    def test_zero_days_is_allowed(self, monkeypatch, caldav_server, fake_calendar):
        monkeypatch.setenv("SYNC_DAYS_BACK", "0")

        search, before, after = self.searched_window(caldav_server, fake_calendar)

        assert before <= search["start"] <= after

    def test_empty_setting_uses_the_default(self, monkeypatch, caldav_server, fake_calendar):
        monkeypatch.setenv("SYNC_DAYS_BACK", "")
        monkeypatch.setenv("SYNC_DAYS_AHEAD", "")

        search, _, _ = self.searched_window(caldav_server, fake_calendar)

        assert search["end"] - search["start"] == timedelta(days=120)

    @pytest.mark.parametrize("name", ["SYNC_DAYS_BACK", "SYNC_DAYS_AHEAD"])
    @pytest.mark.parametrize("value", ["soon", "1.5", "-1"])
    def test_invalid_setting_raises_before_connecting(
        self, monkeypatch, caldav_server, uploads, name, value
    ):
        monkeypatch.setenv(name, value)

        with pytest.raises(ValueError, match=f"{name} must be a whole number of days"):
            sync.sync_caldav_to_blob()

        assert caldav_server.connections == []
        assert uploads == []

    def test_every_calendar_is_searched_with_the_same_window(
        self, caldav_server, fake_calendar
    ):
        work, home = fake_calendar("Work"), fake_calendar("Home")
        caldav_server.calendars_list = [work, home]

        sync.sync_caldav_to_blob()

        assert len(work.searches) == len(home.searches) == 1
        assert work.searches == home.searches

    def test_recurring_event_keeps_its_rule_and_overrides(
        self, caldav_server, fake_calendar, fake_object, fixture_ics, uploads
    ):
        caldav_server.calendars_list = [
            fake_calendar("Work", [fake_object(fixture_ics("recurring_with_overrides.ics"))])
        ]

        sync.sync_caldav_to_blob()

        events = vevents(uploaded_calendar(uploads))
        masters = [e for e in events if "RRULE" in e]
        source = next(
            e for e in Calendar.from_ical(fixture_ics("recurring_with_overrides.ics")).walk("VEVENT")
            if "RRULE" in e
        )
        assert len(masters) == 1
        assert masters[0]["RRULE"].to_ical() == source["RRULE"].to_ical()
        assert masters[0]["DTSTART"].to_ical() == source["DTSTART"].to_ical()
        assert [e for e in events if "RECURRENCE-ID" in e]


# --- sync_caldav_to_blob: missing timezones ----------------------------------


class TestSyncAddsMissingTimezones:
    def test_emits_one_vtimezone_per_referenced_tzid(
        self, caldav_server, fake_calendar, fake_object, fixture_ics, uploads
    ):
        caldav_server.calendars_list = [
            fake_calendar(
                "Work",
                [
                    fake_object(fixture_ics("recurring_with_overrides.ics")),
                    fake_object(fixture_ics("new_york_event.ics")),
                ],
            ),
            fake_calendar("Personal", [fake_object(fixture_ics("utc_event.ics"))]),
        ]

        sync.sync_caldav_to_blob()

        assert sorted(vtimezone_ids(uploaded_calendar(uploads))) == [
            "America/New_York",
            "Asia/Shanghai",
        ]

    def test_source_vtimezones_are_not_duplicated(
        self, caldav_server, fake_calendar, fake_object, fixture_ics, uploads
    ):
        # Two objects that each carry their own Asia/Shanghai VTIMEZONE
        document = fixture_ics("recurring_with_overrides.ics")
        caldav_server.calendars_list = [
            fake_calendar("Work", [fake_object(document), fake_object(document)])
        ]

        sync.sync_caldav_to_blob()

        assert vtimezone_ids(uploaded_calendar(uploads)) == ["Asia/Shanghai"]

    def test_floating_and_utc_events_need_no_vtimezone(
        self, caldav_server, fake_calendar, fake_object, fixture_ics, uploads
    ):
        caldav_server.calendars_list = [
            fake_calendar(
                "Work",
                [
                    fake_object(fixture_ics("utc_event.ics")),
                    fake_object(fixture_ics("all_day_recurring.ics")),
                ],
            )
        ]

        sync.sync_caldav_to_blob()

        assert vtimezone_ids(uploaded_calendar(uploads)) == []


# --- sync_caldav_to_blob: upload and configuration ---------------------------


class TestSyncUpload:
    def test_uploads_once_with_expected_parameters(self, uploads, fake_env):
        sync.sync_caldav_to_blob()

        assert len(uploads) == 1
        call = uploads[0]
        assert call["path"] == fake_env["BLOB_PATH"]
        assert call["access"] == "public"
        assert call["content_type"] == "text/calendar; charset=utf-8"
        assert call["add_random_suffix"] is False
        assert call["allow_overwrite"] is True

    def test_cache_control_max_age_is_60(self, uploads):
        # Without it Blob serves the file with max-age=2592000 (30 days)
        sync.sync_caldav_to_blob()

        assert uploads[0]["cache_control_max_age"] == 60

    def test_ics_url_is_logged_but_not_returned(self, capsys):
        result = sync.sync_caldav_to_blob()

        assert FAKE_ICS_URL in capsys.readouterr().out
        assert FAKE_ICS_URL not in str(result)

    def test_missing_blob_path_raises_before_connecting(
        self, monkeypatch, caldav_server, uploads
    ):
        monkeypatch.delenv("BLOB_PATH")

        with pytest.raises(ValueError, match="BLOB_PATH"):
            sync.sync_caldav_to_blob()

        assert caldav_server.connections == []
        assert uploads == []

    @pytest.mark.parametrize("name", ["CALDAV_URL", "CALDAV_USERNAME", "CALDAV_PASSWORD"])
    def test_missing_caldav_setting_raises_before_connecting(
        self, monkeypatch, caldav_server, uploads, name
    ):
        monkeypatch.delenv(name)

        with pytest.raises(ValueError, match="CALDAV_URL, CALDAV_USERNAME, CALDAV_PASSWORD"):
            sync.sync_caldav_to_blob()

        assert caldav_server.connections == []
        assert uploads == []


# --- installed vercel-blob ----------------------------------------------------


class TestInstalledBlobLibrary:
    """The other tests replace put_blob with a recorder, so they keep passing
    when a vercel-blob release renames or drops an argument. These check the
    call sync.py makes against the installed library, without uploading."""

    def test_real_put_blob_accepts_the_arguments_sync_passes(self, uploads):
        sync.sync_caldav_to_blob()
        call = dict(uploads[0])
        path, data = call.pop("path"), call.pop("data")

        # Raises TypeError on an unknown, renamed or missing argument
        inspect.signature(real_put_blob).bind(path, data, **call)

    def test_real_put_blob_result_has_the_url_sync_logs(self):
        result_type = typing.get_type_hints(real_put_blob)["return"]

        assert "url" in typing.get_type_hints(result_type)


# --- sync route ---------------------------------------------------------------


@pytest.fixture
def client():
    sync.app.config["TESTING"] = True
    return sync.app.test_client()


class TestSyncRoute:
    # The scheduler's request path isn't documented, so every path must sync
    @pytest.mark.parametrize("path", ["/api/sync", "/", "/anything/else"])
    def test_post_syncs_on_any_path(self, client, uploads, path):
        response = client.post(path)

        assert response.status_code == 200
        assert response.get_json() == {
            "status": "success",
            "message": "Successfully synchronized 0 events from 0 calendars",
        }
        assert [call["path"] for call in uploads] == [FAKE_ENV["BLOB_PATH"]]

    def test_get_does_not_sync(self, client, uploads):
        assert client.get("/api/sync").status_code == 405
        assert uploads == []

    def test_error_returns_500_json_and_logs(self, client, monkeypatch, uploads, capsys):
        monkeypatch.delenv("BLOB_PATH")

        response = client.post("/api/sync")

        assert response.status_code == 500
        assert response.get_json() == {
            "status": "error",
            "message": "Missing required environment variable: BLOB_PATH",
        }
        assert uploads == []
        assert "Sync failed" in capsys.readouterr().err

    def test_all_calendars_failing_returns_500(
        self, client, caldav_server, fake_calendar, uploads
    ):
        caldav_server.calendars_list = [fake_calendar("Work", error=TimeoutError("slow"))]

        assert client.post("/api/sync").status_code == 500
        assert uploads == []

    def test_response_never_contains_ics_url(self, client):
        response = client.post("/api/sync")

        assert FAKE_ICS_URL not in response.get_data(as_text=True)


class TestCaldavLogging:
    def test_ical_fixup_warning_is_dropped(self, caplog):
        with caplog.at_level(logging.WARNING, logger="caldav"):
            logging.getLogger("caldav").warning(
                "Ical data was modified to avoid compatibility issues\nSUMMARY:Private"
            )
            logging.getLogger("caldav").warning("Some other caldav warning")

        messages = [record.getMessage() for record in caplog.records]
        assert messages == ["Some other caldav warning"]
