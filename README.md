# caldav-to-ics
A Next.js and Python calendar tool that syncs with CalDAV server and exports events to one ICS file.

## Context
If you have a CalDAV server and would like to sync events to Google Calendar or others for streamlined calendar management, you don't have many choices - iOS/macOS support CalDAV but only for local usage; DAVx5 requires you to keep running an Android application.

For jobs like scheduled calendar event synchronization, something that can be run on the server would be the ideal solution. This project provides a tool that runs on the server for syncing between CalDAV servers and ICS format, which can then be imported to various calendar services.

This tool can be easily deployed to cloud platforms like Vercel, or you can containerize it with Docker for deployment on your home server.

## Usage
The tool allows you to:
- Connect to a CalDAV calendar server
- Export events to ICS format. Each sync covers the events that take place from 30 days back to 90 days ahead; recurring events keep repeating beyond that. Set `SYNC_DAYS_BACK` and `SYNC_DAYS_AHEAD` to change the range
- Upload/update to an ICS file on cloud storage (Vercel Blob in current code)
- Get a URL to the ICS file and subscribe to it in Google Calendar or use scripts like [GAS-ICS-Sync](https://github.com/derekantrican/GAS-ICS-Sync)
> *Note: The ICS URL is printed to the Vercel function logs after each sync. You can also copy it from the Blob store.*
- Scheduled synchronization every hour with [Vercel Schedules](https://vercel.com/docs/schedules), configurable in `vercel.json`. Each run is listed in the schedule's execution history on Vercel
- A simple interface to check last sync time and trigger manual synchronization. Sync Now asks the scheduler for an extra run; it is refused for 10 minutes after a successful sync, since anyone who can open the page can press it
- The sync function is private: it has no public URL and only Vercel's scheduler can run it, so there is no secret to configure
- If every calendar fails to load (e.g. the server times out), the sync fails instead of replacing the ICS with an empty one

![Screenshot of User Interface](https://github.com/user-attachments/assets/9bf0945d-006d-4fe4-b16c-c979358753fd)

### Example
For Lark/Feishu calendar users, you can retrieve CalDAV server details from settings of desktop application and use this tool to create an ICS file that you can then subscribe to in Google Calendar.

## Run Locally

- Clone this repo
- Add local environment variables by copying the `.env.example` file and enter values:
 
| Variable | Description |
 |--------|------|
 | `BLOB_READ_WRITE_TOKEN` | Your Vercel Blob token |
 | `BLOB_PATH` | Filename for the ICS file on your Vercel Blob (see below) |
 | `CALDAV_URL` | CalDAV server url |
 | `CALDAV_USERNAME` | CalDAV server username |
 | `CALDAV_PASSWORD` | CalDAV server password |
 | `SYNC_DAYS_BACK` | Optional. How many days of past events to sync (default `30`) |
 | `SYNC_DAYS_AHEAD` | Optional. How many days of upcoming events to sync (default `90`) |

The blob URL is public, so `BLOB_PATH` should be unguessable. Generate one and use the same value locally and on Vercel:

```bash
echo "calendar-$(openssl rand -hex 16).ics"
```

- Install [uv](https://docs.astral.sh/uv/getting-started/installation/) for Python dependency management
- Install the dependencies:
```bash
pnpm install
```

- Run the development server:

```bash
pnpm run dev
```

Open [http://localhost:3000](http://localhost:3000) in your browser to see the result.

There is no scheduler locally, so Sync Now posts straight to the Flask server on `http://127.0.0.1:5328/api/sync` – feel free to change the port in `package.json` (you'll also need to update it in `app/actions.js`).

## Deploy to Vercel
- Clone this repo and deploy on Vercel
- Create a Blob store and connect it to the project — keep the 'Add a read-write token env var to this connection' option checked, so `BLOB_READ_WRITE_TOKEN` is set for you
- Add Environment Variables in project settings: `BLOB_PATH` (the same value you generated above), `CALDAV_URL`, `CALDAV_USERNAME` and `CALDAV_PASSWORD`. To sync a different range of days, also add `SYNC_DAYS_BACK` and `SYNC_DAYS_AHEAD` (optional, see the table above)
- Vercel Schedules is in beta: the deployment fails if it isn't enabled for your team yet
- Enable 'Fluid Compute' in the 'Functions' section of project settings to receive up to 300s of max duration for syncing larger calendars
- Re-deploy and visit project domain to see the result

## Tech Stack
- Next.js as the frontend
- Python/Flask server hosted as [Python serverless functions](https://vercel.com/docs/concepts/functions/serverless-functions/runtimes/python), as the backend API
- Python packages:
  - [caldav](https://github.com/python-caldav/caldav): Connect and get events from CalDAV server
  - [icalendar](https://github.com/collective/icalendar): Process ICS format

## Acknowledgements
- https://xuanwo.io/reports/2023-35/
- https://jia.je/software/2025/02/04/feishu-dump-calendar/
- https://github.com/python-caldav/caldav/issues/459 - for fixing caldav's compatibility issue with Lark/Feishu's CalDAV server
