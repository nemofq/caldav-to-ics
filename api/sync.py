import logging
import os
import sys
import traceback
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv
from caldav import DAVClient
from icalendar import Calendar
from vercel.blob.sync import put_blob
from flask import Flask, jsonify

app = Flask(__name__)

# load local env
load_dotenv('.env.local')

# The sync window: events that occur from this many days before now to this
# many days after it. Override with SYNC_DAYS_BACK and SYNC_DAYS_AHEAD.
DEFAULT_DAYS_BACK = 30
DEFAULT_DAYS_AHEAD = 90

class _DropIcalFixupWarnings(logging.Filter):
    """Drop caldav's "Ical data was modified" warning.

    caldav logs it whenever it cleans up a server's iCalendar data (Feishu
    sends trailing spaces, for example). It is harmless, and it copies the
    event's text, including titles and meeting links, into the logs.
    """

    def filter(self, record):
        return not str(record.msg).startswith("Ical data was modified")


logging.getLogger("caldav").addFilter(_DropIcalFixupWarnings())

def fold_cancelled_overrides(calendar):
    """Replace cancelled recurrence overrides with EXDATEs on their masters.

    Feishu deletes a previously edited occurrence by marking its override
    (RECURRENCE-ID) STATUS:CANCELLED, without adding an EXDATE to the master.
    That's valid iCalendar, but consumers such as GAS-ICS-Sync drop cancelled
    events outright, which resurrects the occurrence from the RRULE. EXDATE
    is the form every consumer understands. Returns the number folded.
    """
    vevents = [c for c in calendar.subcomponents if c.name == 'VEVENT']
    masters = {}
    for component in vevents:
        if 'RECURRENCE-ID' not in component:
            masters.setdefault(str(component.get('UID')), []).append(component)

    folded = 0
    for component in vevents:
        if ('RECURRENCE-ID' not in component
                or str(component.get('STATUS', '')).upper() != 'CANCELLED'):
            continue
        uid_masters = masters.get(str(component.get('UID')))
        if not uid_masters:
            continue
        for master in uid_masters:
            # Same value type and TZID as the RECURRENCE-ID, so it matches the
            # instance the RRULE generates
            master.add('EXDATE', component['RECURRENCE-ID'].dt)
        calendar.subcomponents.remove(component)
        folded += 1
    return folded

def window_days(name, default):
    """Read a number of days for the sync window from the environment."""
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    try:
        days = int(value)
    except ValueError:
        days = -1
    if days < 0:
        raise ValueError(f"{name} must be a whole number of days, 0 or more")
    return days

def sync_caldav_to_blob():

    # Read configuration from environment variables
    caldav_url = os.environ.get("CALDAV_URL")
    caldav_username = os.environ.get("CALDAV_USERNAME")
    caldav_password = os.environ.get("CALDAV_PASSWORD")
    blob_path = os.environ.get("BLOB_PATH")

    # Validate BLOB_PATH is provided
    if not blob_path:
        raise ValueError("Missing required environment variable: BLOB_PATH")

    # Validate required environment variables
    if not all([caldav_url, caldav_username, caldav_password]):
        raise ValueError("Missing required environment variables: CALDAV_URL, CALDAV_USERNAME, CALDAV_PASSWORD")

    # The window of events to sync, around the time of this run
    now = datetime.now(timezone.utc)
    window_start = now - timedelta(days=window_days("SYNC_DAYS_BACK", DEFAULT_DAYS_BACK))
    window_end = now + timedelta(days=window_days("SYNC_DAYS_AHEAD", DEFAULT_DAYS_AHEAD))

    # Connect to CalDAV server
    client = DAVClient(
        url=caldav_url,
        username=caldav_username,
        password=caldav_password
    )

    # Get all calendars
    calendars = client.principal().calendars()

    # Create an integrated iCalendar
    combined_calendar = Calendar()
    combined_calendar.add('prodid', '-//CalDAV to ICS//EN')
    combined_calendar.add('version', '2.0')
    combined_calendar.add('calscale', 'GREGORIAN')
    combined_calendar.add('method', 'PUBLISH')

    # Collect the events in the window from all calendars
    event_count = 0
    calendar_count = len(calendars)
    failed_calendars = 0
    failure_types = set()

    for calendar in calendars:
        try:
            # A recurring event comes back whole (its rule, edited occurrences
            # and exclusions) when any occurrence is inside the window, so it
            # keeps repeating past the window in the ICS
            events = calendar.search(event=True, start=window_start, end=window_end)

            for event in events:
                # Some servers return stubs without data: fetch it. Wrap in
                # try/except to skip objects the server lists but can't serve
                try:
                    if not event.data:
                        event.load()
                except Exception:
                    continue

                event_data = event.data
                if not event_data:
                    continue

                cal = Calendar.from_ical(event_data)

                # Only add VEVENT components to the integrated calendar
                for component in cal.walk():
                    if component.name == 'VEVENT':
                        combined_calendar.add_component(component)
                        event_count += 1
        except Exception as e:
            failed_calendars += 1
            failure_types.add(type(e).__name__)
            print(f"Error processing calendar {calendar.name}: {str(e)}", file=sys.stderr)

    # One broken calendar is skipped, but if every calendar failed (e.g. the
    # server timed out) uploading would replace the ICS with an empty one
    if calendar_count and failed_calendars == calendar_count:
        # Exception type names only: messages can carry the CalDAV URL
        reasons = ", ".join(sorted(failure_types))
        raise RuntimeError(f"All {calendar_count} calendars failed to load ({reasons})")

    event_count -= fold_cancelled_overrides(combined_calendar)

    # Only VEVENTs are copied above, so emit a VTIMEZONE for every TZID they
    # reference. Without these, some clients treat TZID times as floating/UTC,
    # which breaks EXDATE matching and resurrects deleted occurrences.
    combined_calendar.add_missing_timezones()

    # Convert the integrated calendar to iCalendar data
    ical_data = combined_calendar.to_ical()

    # Upload to Vercel Blob. The sync put_blob() reuses the SDK's
    # process-wide default session, so nothing leaks per invocation.
    uploaded = put_blob(
        blob_path,
        ical_data,
        access="public",
        content_type="text/calendar; charset=utf-8",
        add_random_suffix=False,
        # 60s is Blob's floor — it clamps anything lower up to this. Required:
        # omitting it entirely serves max-age=2592000 (30 days).
        cache_control_max_age=60,
        allow_overwrite=True,
    )

    # Logged, never returned: the ICS URL is secret, and function logs are
    # owner-only.
    print(f"Uploaded ICS to {uploaded.url}")

    result = {
        "status": "success",
        "message": f"Successfully synchronized {event_count} events from {calendar_count} calendars"
    }
    if failed_calendars:
        result["skipped_calendars"] = failed_calendars
    return result

# On Vercel this function is private: vercel.json gives it a schedule trigger,
# so only the scheduler can invoke it, on the hourly schedule or when Sync Now
# asks for a run. The path of the scheduler's request isn't documented, so any
# path is accepted.
@app.route("/", defaults={"path": ""}, methods=["POST"])
@app.route("/<path:path>", methods=["POST"])
def api_sync(path):
    try:
        result = sync_caldav_to_blob()
    except Exception as e:
        # stderr shows up as an error in the Vercel logs, and the 500 marks
        # the run as failed
        print("Sync failed:", file=sys.stderr)
        traceback.print_exc()
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500

    return jsonify(result), 200
