# YouTube Transcripts

This directory contains a script that automatically fetches transcripts from YouTube videos, processes them with AI, and generates comprehensive markdown files with summaries, chapters, and cleaned-up content.

## What the Script Does

The `transcripts.py` script performs the following operations:

1. **Fetches Video Metadata**: Retrieves video information from the YouTube Data API v3
2. **Downloads Transcripts**: Gets raw transcripts from YouTube's automatic captions
3. **AI Processing**: Uses OpenAI to:
   - Generate concise summaries of each video
   - Clean up and improve transcript readability (if the cleaned text is still much shorter than the original after a retry, only the raw transcript is written). Captions do not say who is speaking, so speaker labels that the cleanup adds in the common forms (such as `**Marty:**`) are removed unless the captions themselves have that label, and headings it adds are removed (kept as plain text when their words were spoken)
   - Create YouTube-style chapters with timestamps (human-written timestamps in the description are reused; no generic or repeated chapter titles; the list always starts at 00:00:00 (with a neutral "Intro" when the first part has no chapter of its own) and has at least three chapters, otherwise there are none; none for very short videos)
4. **Rate Limiting**: Includes built-in delays to respect API limits:
   - 5-15 second random delays between pagination requests
   - 10-30 second random delays between video processing
   - Initial 5-15 second delay before starting
5. **Smart Skipping**: Skips videos that already have a transcript (matched on the YouTube video ID in the
   `URL:` line, so retitled or republished videos are not added twice) and videos whose description still has
   template placeholders such as `[INSERT DESCRIPTION]` (picked up on a later run once the metadata is filled in).
   Only public, finished videos are processed: private and unlisted videos and livestreams or premieres that have
   not aired yet are skipped (logged with the video ID and reason only, never the title), because this repository is public.
   Skips for template placeholders, non-public videos and livestreams that have not aired are only retried while the
   video is inside the run's window (14 days for the weekly run). To backfill an older video once it is public or its
   metadata is fixed, run `python3 transcripts.py --start <ISO date> --end <ISO date>` (for example
   `--start 2026-11-01T00:00:00Z --end 2026-11-30T00:00:00Z`) and open a PR with the result.
   `python check_duplicates.py --base origin/main` fails if a newly added transcript duplicates an existing video;
   the `Check transcripts` workflow runs it on pull requests.
6. **Markdown Generation**: Creates comprehensive markdown files with:
   - Video title, description, and URL
   - AI-generated summary
   - YouTube-style chapters with timestamps
   - Cleaned-up transcript
   - Raw YouTube transcript

## How this runs

The transcripts are refreshed automatically every week by the GitHub Actions workflow
[`.github/workflows/refresh-transcripts.yml`](../.github/workflows/refresh-transcripts.yml).

- **Owners:** [@nicolevanderhoeven](https://github.com/nicolevanderhoeven) and [@moxious](https://github.com/moxious) (David Allen), listed in `.github/CODEOWNERS`.
- **Schedule:** Mondays at 06:17 UTC.
- **What it does:** fetches transcripts of videos published in the last 14 days (the official YouTube captions API; auto-generated English captions are used when there is no manual track), writes summaries, chapters and cleaned-up text with OpenAI, regenerates `recurring-shows.md` and `community-calls.md`, and opens a pull request labelled `devrel`. It never commits directly. Review the PR (skim the new transcripts) and merge it.
- **Secrets:** none are stored in GitHub. The workflows read them from Vault (`ci/repo/grafana/developer-advocacy/`) at run time with `grafana/shared-workflows/actions/get-vault-secrets` and GitHub OIDC: the refresh uses `youtube-transcripts` (`client_id`, `client_secret`, `refresh_token`) and `openai` (`api_key`); the public-video audit uses a plain YouTube Data API key at `youtube-transcripts:api_key`.
- **Why the official API:** YouTube blocks cloud runners (and now many home connections) from the unofficial `youtube_transcript_api` the script used before. The official `captions.list` + `captions.download` calls cost 250 quota units per video, so a normal week (about 10 videos) uses roughly 2,700 of the 10,000 daily units. The run stops cleanly with a message when it nears the budget (`YOUTUBE_QUOTA_BUDGET`, default 9000); the videos left over are picked up next week.

### Audit: every transcript is for a public video

[`.github/workflows/audit-transcripts.yml`](../.github/workflows/audit-transcripts.yml) runs Mondays at 08:17 UTC (after the refresh) and runs `python audit_public.py` from `transcripts/`. It asks the YouTube Data API, with a plain API key read from Vault (`youtube-transcripts`, `api_key`), whether the video of every transcript is public, and fails when one is not (for example a file added by hand, or a video made private later). It also counts and fails on transcript files that cannot be read or have no recognized source video ID; `README.md`, `recurring-shows.md` and `community-calls.md` are excluded. If the key is missing or the Vault step fails, the run skips with a notice; a skipped run has not checked any video's visibility.

The repository is public, so the logs show **counts only**. To see which files are affected, run it privately from `transcripts/`: `YOUTUBE_API_KEY=... python audit_public.py --details`. Correct unreadable files or missing source IDs, remove transcripts whose videos are not public, and re-run `python recurring_shows_index.py`. Removing a file does not remove its content from Git history or existing clones and forks.

### Run it manually

Actions tab, "Refresh YouTube transcripts", "Run workflow". Set `days` to go further back and tick `dry_run` to fetch and regenerate without opening a PR. Or from a terminal: `gh workflow run refresh-transcripts.yml -f days=30`.

### Regenerate existing transcripts

`transcripts.py` normally skips a video that already has a transcript. To rebuild existing ones with the
current generator (for example after the generator improves), use regenerate mode. It overwrites the
existing file in place, keeping its filename so links to it do not break, and uses exactly the same path as a
new transcript: official captions API, OpenAI summary, cleanup and chapters. Non-public or unaired videos,
videos with a template placeholder in the description, and videos without usable captions are skipped and their
file is left untouched. It needs OpenAI credentials, because without them the files would be overwritten with
"Summary not available".

A failure on one video (an OpenAI or YouTube error) is logged by video ID and does not stop the batch; that video
keeps its old file and the IDs are listed at the end (and in the job summary of a workflow run) so you can rerun
them with `--video-ids=`. A result that is worse than the existing file (the "Summary not available" fallback, no
chapters, or no cleaned-up text where the file had them) is not written either and counts as a failure. When any
video failed, `transcripts.py` exits with status 3; the workflow still opens the PR with the videos that were
regenerated and then fails the job. An OpenAI error that every video would hit (a rejected or revoked key, no
access, an unknown model, no credit left) stops the batch at once with an error, so it does not spend 250 quota
units on each remaining video. `--regenerate` refuses `--days`, `--start`, `--end`, `--channel` and
`--playlist` (it would ignore them), `--video-ids` together with `--limit` or `--offset`, and a `--limit` below 1 or
a negative `--offset`, and `--video-ids` with no IDs in it. The workflow passes every input it was given, so
the same combinations fail there too. Always read the regenerated text against its raw transcript before
merging: invented speaker labels in the common forms (`**Name:**`, `Name: "..."`, `Speaker 1:`, or several
lines of a chunk starting `Name:`) and headings are removed automatically, but a label in another form, a
reworded sentence or an invented one can still get through.

```bash
# Specific videos
python3 transcripts.py --regenerate --video-ids=ID1,ID2
# A batch: the 10 oldest transcripts (by filename, so publish time), then the next 10
python3 transcripts.py --regenerate --limit 10
python3 transcripts.py --regenerate --limit 10 --offset 10
```

Or run the workflow ("Run workflow" with `regenerate` ticked and `video_ids`, or `limit` and `offset`), which
reads the credentials from Vault and opens a PR with the changed files. Scheduled runs are unchanged.

**Quota maths:** each video costs 250 units (a `captions.list` at 50 plus a `captions.download` at 200) plus 1 unit
per 50 videos for their details, against 10,000 a day. The run stops at `YOUTUBE_QUOTA_BUDGET` (default 9000), which
is 36 videos per day. The tree has 780 transcript files but only 749 unique video IDs, so about 750 videos; at 36 a day
that is about 21 days if nothing else uses the quota. The
weekly refresh needs about 2,700 units (see above), so on a day with both, a batch of 30 would use
30 x 250 = 7,500 + 2,700 = 10,200, over the 10,000 limit. Run a batch of at most 28 a day
(`--limit 28 --offset 28*N`): 28 x 250 = 7,000 + 2,700 = 9,700. At 28 a day, about 750 videos take about 27 days.

**Time:** the oldest transcripts are often hour-long talks, which take about 3-5 minutes each (up to nine cleanup
calls, one chapter call per window, a summary and a 10-30 second pause), so a batch of 28 can take two hours or
more. Regeneration runs of the workflow therefore get a 240-minute timeout (the weekly run keeps 60). A job killed
by its timeout opens no PR, and the quota and OpenAI spend of that batch are lost. Check the time the first real
batch takes, and use a smaller `limit` if it comes close to the timeout.

**One batch at a time:** every batch opens or updates the same PR branch, `automation/regenerate-transcripts`,
so a new batch replaces the changes of a batch whose PR is still open. Merge (or close) each batch's PR before
starting the next. The weekly refresh and regeneration share one concurrency group, because they spend the
same quota: a run started while another is running waits, but GitHub keeps only one waiting run, so starting a
batch while another run is already waiting cancels the waiting one. That can be a scheduled Monday refresh,
which then shows as cancelled and is skipped for that week; avoid starting batches on Monday mornings (UTC), or
re-run the refresh by hand.
Pass the IDs with `=` (`--video-ids=ID1,ID2`): some video IDs start with `-`, which argparse would otherwise read
as an option. Regeneration PRs use their own branch, `automation/regenerate-transcripts`, so they never overwrite
the weekly refresh PR.

### If it fails

GitHub emails the people who last changed the schedule or triggered the run when a scheduled run fails. Check the run log:

- **`YouTube rejected the OAuth refresh token`**: the token was revoked (the channel manager who signed in left, changed their password or removed the app). Sign in again with the steps below and replace `refresh_token` in Vault.
- **`Stopping to stay under the YouTube API quota`**: normal after a large backfill. Re-run after midnight Pacific time.
- **Vault errors**: check the secrets still exist under `ci/repo/grafana/developer-advocacy/` and ask the platform team.
- **PR step fails**: the repo setting "Allow GitHub Actions to create and approve pull requests" must be on, and the `devrel` label must exist.
- **Not allowed to download captions for video ...**: the signed-in account must be a manager of the channel that owns the video.

### One-time OAuth setup (channel manager)

The OAuth consent screen of the Google Cloud project is "In production" (checked 2026-11-09), so refresh tokens do not expire after 7 days.

1. In the Google Cloud project (YouTube Data API v3 enabled), create an OAuth client of type **Desktop app**. Note the client ID and secret.
2. As a person who can edit the channel's videos, run `python3 get_refresh_token.py` in this directory (standard library only). It asks for the client ID and secret, opens your browser, and prints a refresh token to the terminal. Nothing is written to disk.
3. Give the client ID, client secret and refresh token to the platform team to store in Vault (never in the repo, an issue, chat or a GitHub secret).
4. Run the workflow manually with `dry_run` ticked to check it works.

To use the official API locally, set `YOUTUBE_OAUTH_CLIENT_ID`, `YOUTUBE_OAUTH_CLIENT_SECRET` and `YOUTUBE_OAUTH_REFRESH_TOKEN` in `.env`. Without them the script falls back to the unofficial API, which only works from some home or office connections. Use `python3 transcripts.py --days 14` for the same window as the weekly run, and `python3 -m unittest discover -s tests` for the tests.

## Quickstart

The easiest way to get started is to use the provided setup script:

```bash
cd transcripts
./run.sh
```

This script will automatically:
- Verify all required files exist (requirements.txt, transcripts.py, .env)
- Create and activate a virtual environment
- Install dependencies
- Run the transcripts script

If any required files are missing, the script will provide helpful instructions.

## Local Setup (Manual)

If you prefer to set things up manually or want more control:

### 1. Create Virtual Environment
```bash
python3 -m venv venv
source venv/bin/activate
pip3 install -r requirements.txt
```

### 2. Configure Environment Variables
```bash
# Copy the example environment file
cp env.example .env

# Edit .env and add your API keys
nano .env
```

Required environment variables:
- `API_KEY`: Your YouTube Data API v3 key
- `OPENAI_API_KEY`: Your OpenAI API key (for AI processing)

### 3. Get API Keys

#### YouTube Data API v3 Key:
1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create a new project or select existing one
3. Enable YouTube Data API v3
4. Create credentials (API Key)
5. Copy the API key to your `.env` file

#### OpenAI API Key:
1. Go to [OpenAI Platform](https://platform.openai.com/)
2. Sign in or create account
3. Go to API Keys section
4. Create new secret key
5. Copy the key to your `.env` file

## Running the Script Locally

### Basic Usage
```bash
# Process up to 10 videos from the Grafana channel
python3 transcripts.py

# Process a specific number of videos
python3 transcripts.py -l 5

# Process videos from a specific date range
python3 transcripts.py -s 2025-01-01T00:00:00Z -e 2025-12-31T23:59:59Z

# Process videos from a specific playlist
python3 transcripts.py -p PLAYLIST_ID
```

### Command Line Options
- `-l, --limit`: Limit number of videos to process
- `-c, --channel`: YouTube channel ID (default: UCYCwgQAMm9sTJv0rgwQLCxw)
- `-p, --playlist`: YouTube playlist ID
- `-s, --start`: Start date (ISO 8601 format)
- `-e, --end`: End date (ISO 8601 format)
- `--regenerate`, `--video-ids`, `--offset`: rebuild existing transcripts (see [Regenerate existing transcripts](#regenerate-existing-transcripts))

## Output Files

Transcript files are saved in the `transcripts/` directory with the format:
`YYYY-MM-DDTHH:MM:SSZ-video-title.md`

Each file contains:
- Video metadata (title, description, URL, publish date)
- AI-generated summary
- YouTube-style chapters with timestamps
- Cleaned-up transcript
- Raw YouTube transcript

## Recurring Shows Index

`recurring-shows.md` is a single index of every recurring show on the channel: all community calls (Loki, Tempo, Mimir, Alloy, Beyla, Pyroscope, OnCall, OpenTelemetry and Campfire), Office Hours, The Context Window, Grafana for Beginners, Zero to Hero: Loki, Café con Grafana and other series. Shows are grouped by show, episodes are listed newest first, and each line has the date, title, a one-line topic and the YouTube link. The file is generated from the transcript files and should not be edited by hand. `community-calls.md` is a short generated file that points to the community call sections.

The show-detection rules (title patterns) are listed at the top of `recurring_shows_index.py`. A title containing "community call" is a community call; other series are recognised by title patterns such as "Office Hours" or "The Context Window". To add a new show, add a pattern to `SERIES_SHOWS` (or a product to `COMMUNITY_CALL_SHOWS`). The script prints any title that looks like an episode of an unknown series ("Ep 3", "#12", "Part 2") on stderr so new shows are noticed.

After fetching new transcripts, regenerate the index (standard library only, no API keys or virtual environment needed):

```bash
python3 recurring_shows_index.py
```

## Troubleshooting

### Common Issues
1. **API Key Errors**: Verify your API keys are correct and have proper permissions
2. **Rate Limiting**: The script includes built-in delays, but you may need to wait if you hit quotas
3. **No New Videos**: The script skips videos that already have transcripts
4. **Network Issues**: Check your internet connection and try again

### Rate Limiting
The script includes aggressive rate limiting to handle API quotas:
- Random delays between 5-15 seconds for pagination
- Random delays between 10-30 seconds between videos
- Initial delay of 5-15 seconds before starting

If you still encounter rate limiting issues, try reducing the limit or waiting between runs.

### Filenames, titles and ordering
Files are named `<publish time>-<title slug>.md`, so a directory listing is in publish order. When several videos of
a series are uploaded out of order (for example `02` published before `01`), they sort in the order they were
published; that is intentional and not rewritten. YouTube cuts titles at 100 characters: a title of exactly that
length is completed from the first line of the description when that line continues it, left as it is when it
clearly ends (final punctuation, or the description has the whole title at the end of a line, or followed by
`.`, `!` or `?` and then whitespace or the end of the line), and otherwise marked with an
ellipsis (…) and a warning logged once per video. The model is not given the publish date, so a summary cannot
call it the event date. The summary prompt (not the cleanup or chapter prompts) tells the model to take the event
type from the title and description only; this is not enforced, and the output is not checked.
Repeated lines in a description (such as a doubled "Thanks for watching!") are written once.
Personal contact links are not copied from the description: a "Contact <name>:" (or "Contacto <name>:") block
loses every link that is not Grafana's own (the heading goes too when nothing is left), and elsewhere a link to a
person's LinkedIn (`/in/`), X/Twitter, Mastodon, Bluesky, Instagram, TikTok, Threads, Facebook or GitHub profile is
removed. Grafana's own accounts, grafana.com links, well-known open source project accounts (such as
`github.com/open-telemetry` or `x.com/prometheusio`), repositories and other content links are kept.
