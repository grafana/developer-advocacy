import html
import os
import argparse
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from youtube_transcript_api import YouTubeTranscriptApi
from youtube_transcript_api import TranscriptsDisabled, NoTranscriptFound, VideoUnavailable
from dotenv import load_dotenv
from slugify import slugify
import openai
import sys
import time
import random
import contextlib
import re
import urllib.parse
from datetime import datetime, timedelta, timezone

import captions_api
from check_duplicates import video_id_in_text

load_dotenv()

# Env var setup
# If this first one is missing, run fails, which is good.
youtube_key = os.environ.get('API_KEY')
# Second one is optional, but if it's missing, we'll skip the summary and cleanup.
openai_key = os.environ.get("OPENAI_API_KEY","")
# Optional. With OAuth credentials of a channel manager (see README.md, "How this runs") transcripts
# come from the official captions API, which works from cloud runners. Without them the unofficial
# youtube_transcript_api is used, which only works from a normal home or office connection.
oauth_credentials = captions_api.credentials_from_env()

_captions_client = None


def get_captions_client():
    """The shared official-API client, or None when no OAuth credentials are configured."""
    global _captions_client
    if oauth_credentials and _captions_client is None:
        _captions_client = captions_api.CaptionsClient(
            captions_api.build_youtube_client(*oauth_credentials),
            captions_api.QuotaTracker(captions_api.budget_from_env()))
    return _captions_client


def build_youtube():
    """A YouTube Data API client: the OAuth one when configured (no API_KEY needed), else the key."""
    client = get_captions_client()
    if client:
        return client.youtube
    return build('youtube', 'v3', developerKey=youtube_key)

def get_playlist_videos(playlist_id):
    youtube = build_youtube()
    
    video_ids = []
    next_page_token = None

    # This returns a list of youtube:playlistItem with rate limiting
    while True:
        try:
            # Build request parameters
            request_params = {
                'part': 'snippet',
                'playlistId': playlist_id,
                'maxResults': 50
            }
            
            # Only add pageToken if it's not None
            if next_page_token:
                request_params['pageToken'] = next_page_token
                
            request = youtube.playlistItems().list(**request_params)
            response = request.execute()

            for item in response['items']:
                video_ids.append(item['snippet']['resourceId']['videoId'])
            
            next_page_token = response.get('nextPageToken')
            if not next_page_token:
                break
                
            # Rate limiting between pagination requests
            delay = random.uniform(3, 8)  # Random delay between 3-8 seconds
            print(f"Waiting {delay:.1f} seconds before next page...")
            time.sleep(delay)
            
        except HttpError as e:
            if e.resp.status == 403 and 'quota' in str(e).lower():
                print("Quota exceeded while fetching playlist items. Waiting before retry...")
                time.sleep(60)  # Wait 1 minute
                continue
            else:
                print(f"Error fetching playlist items: {e}")
                raise

    # Fetch video details in batches with rate limiting
    videos = []
    batch_size = 50  # YouTube API allows up to 50 IDs per request
    
    for i in range(0, len(video_ids), batch_size):
        batch_ids = video_ids[i:i + batch_size]
        
        try:
            request = youtube.videos().list(
                part='snippet,status',
                id=','.join(batch_ids)
            )
            response = request.execute()
            
            for item in response['items']:
                # The ID only: this runs before the public check and logs are visible.
                print(f"Found video: {item['id']}")
                videos.append(item)
                
            # Rate limiting between batches
            time.sleep(0.2)  # 200ms delay between batches
            
        except HttpError as e:
            if e.resp.status == 403 and 'quota' in str(e).lower():
                print(f"Quota exceeded on video details batch {i//batch_size + 1}. Waiting before retry...")
                time.sleep(60)
                continue
            else:
                print(f"Error fetching video details batch {i//batch_size + 1}: {e}")
                continue

    return videos

def get_channel_videos(channel_id, start_date, end_date):
    """Videos published between start_date and end_date (ISO 8601), newest first.

    Reads the channel's uploads playlist (1 quota unit per page of 50) instead of search.list
    (100 units per page), and stops paging once it is past start_date. Full video details,
    including the whole description, come from videos.list.
    """
    youtube = build_youtube()
    # A channel's uploads playlist ID is its channel ID with the "UC" prefix replaced by "UU".
    uploads = "UU" + channel_id[2:]
    videos = []
    next_page_token = None
    page_count = 0
    max_pages = 40  # Safety limit: 40 pages of 50 videos
    done = False

    while not done and page_count < max_pages:
        try:
            params = {'part': 'snippet,contentDetails', 'playlistId': uploads, 'maxResults': 50}
            if next_page_token:
                params['pageToken'] = next_page_token
            print(f"Listing uploads page {page_count + 1}")
            response = youtube.playlistItems().list(**params).execute()
        except HttpError as e:
            if e.resp.status == 403 and 'quota' in str(e).lower():
                print("Quota exceeded while listing channel uploads. Waiting before retry...")
                time.sleep(60)
                continue
            print(f"Error listing channel uploads: {e}")
            raise

        ids = []
        for item in response['items']:
            published = item['contentDetails'].get('videoPublishedAt') or item['snippet']['publishedAt']
            if published < start_date:
                done = True  # Uploads are newest first, so everything after this is older.
                continue
            if published <= end_date:
                ids.append(item['contentDetails']['videoId'])

        if ids:
            details = youtube.videos().list(part='snippet,status', id=','.join(ids)).execute()
            videos.extend(details['items'])

        next_page_token = response.get('nextPageToken')
        if not next_page_token:
            break
        page_count += 1

    print(f"Found {len(videos)} videos between {start_date} and {end_date}")
    return videos

def get_publish(video):
    snippet = video['snippet']

    if 'publishTime' in snippet:
        return snippet['publishTime']
    return snippet['publishedAt']

def get_id(video):
    if type(video['id']) == str:
        return video['id']
    
    return video['id']['videoId']

def video_ids_in_file(path):
    """The YouTube video ID of a transcript file, as a set of zero or one ID."""
    try:
        with open(path, encoding="utf-8") as file:
            video_id = video_id_in_text(file.read())
        return {video_id} if video_id else set()
    except OSError:
        return set()


def existing_video_ids(directory):
    """The YouTube video IDs of every transcript already written to `directory`.

    The ID is stable when a channel retitles or republishes a video, unlike the
    publish time + title slug in the filename."""
    ids = set()
    for name in os.listdir(directory):
        if name.endswith(".md"):
            ids |= video_ids_in_file(os.path.join(directory, name))
    return ids


# An unfilled YouTube description template, e.g. "[INSTRUCTIONS: EDIT ANY AREA...]",
# "[INSERT DESCRIPTION ...]" or "[Add Pyroscope/GCX docs and blog links]".
# Uppercase INSTRUCTIONS / INSERT / ADD, as in YouTube's own template ("[INSERT DESCRIPTION - ...]"), or a
# title-case/lowercase form with at least three more words ("[Add Pyroscope/GCX docs and blog links]").
# "[Add-on]" and "[Insert coin]" are ordinary text.
PLACEHOLDER = re.compile(
    r"\[\s*(?:(?:INSTRUCTIONS|INSERT|ADD)\b(?!-)|(?i:instructions|insert|add)(?:\s+[^\s\]]+){3,})[^\]]*\]?")


def find_placeholder(description):
    """The first template placeholder left in a video description, or None."""
    match = PLACEHOLDER.search(description or "")
    return match.group(0) if match else None


def not_public_reason(video):
    """Why a video must not be published, or None when it is public and already aired.

    The repository is public, and with a channel manager's OAuth credentials the uploads list also
    holds private and unlisted videos and livestreams that have not started yet."""
    privacy = (video.get('status') or {}).get('privacyStatus')
    if privacy != 'public':
        return f"it is not public (privacy status: {privacy or 'unknown'})"
    broadcast = video['snippet'].get('liveBroadcastContent')
    if broadcast in ('upcoming', 'live'):
        return f"it is a livestream or premiere that has not finished ({broadcast})"
    return None


def should_skip(args, video, known_ids):
    """Why this video should not be transcribed now, or None. Logs the reason."""
    video_id = get_id(video)
    # Check this first and log the ID only: titles of non-public videos must not reach public logs.
    reason = not_public_reason(video)
    if reason:
        print(f"Skipping video {video_id} because {reason}.")
        return "not_public"
    if video_id in known_ids:
        print(f"Skipping video {video_id} because it already has a transcript.")
        return "duplicate"
    if os.path.isfile(file_for_video(args, video)):
        print(f"Skipping video {video_id} because it already has a transcript.")
        return "duplicate"
    placeholder = find_placeholder(video['snippet'].get('description', ''))
    if placeholder:
        print(f"Skipping video {video_id} ({video_title(video)}) because its "
              f"description still has a template placeholder: {placeholder[:60]}. "
              f"It will be picked up once the metadata is filled in.")
        return "placeholder"
    return None


def fetch_transcripts(args, videos):
    processed = []
    # Dedupe on the video ID, including videos handled earlier in this same run.
    known_ids = existing_video_ids(args.path)
    for i, video in enumerate(videos):
        video_id = get_id(video)
        
        if video_id == '':
            print(f"Could not find video ID for video {i+1} of {len(videos)} (fields: {sorted(video)}).")
            continue

        if should_skip(args, video, known_ids):
            continue

        print(f"Processing video {i+1}/{len(videos)}: {video_id}")
        
        # Use improved transcript fetching with retry logic
        try:
            transcript_text, timestamped_text = get_transcript(video_id)
        except captions_api.QuotaExhausted as e:
            print(f"STOPPING EARLY: {e}")
            print(f"{len(processed)} transcripts written; the remaining videos will be picked up on the next run.")
            break
        
        if transcript_text:
            video['transcript'] = transcript_text
            video['timestamped'] = timestamped_text
            processed.append(video)
            write_markdown(args, video)
            known_ids.add(video_id)
        else:
            print(f"Skipping video {video_id} due to transcript issues.")
            
        # Rate limiting between transcript fetches
        if i < len(videos) - 1:  # Don't sleep after the last video
            delay = random.uniform(10, 30)  # Random delay between 10-30 seconds
            print(f"Waiting {delay:.1f} seconds before next video...")
            time.sleep(delay)
    
    return processed

def existing_files_by_id(directory):
    """{video ID: path} of every transcript in `directory`, in filename (so publish time) order.
    If two files claim one video, the first by filename is used."""
    files = {}
    for name in sorted(os.listdir(directory)):
        if name.endswith(".md"):
            path = os.path.join(directory, name)
            for video_id in video_ids_in_file(path):
                files.setdefault(video_id, path)
    return files


def select_regeneration(args, files):
    """The video IDs to regenerate, in order, as a list of (video_id, path).

    --video-ids picks those videos (each must already have a transcript); otherwise --limit takes the
    first N transcripts by filename, which is oldest publish time first and does not change between
    runs, so successive batches need `--offset` to continue where the last one stopped."""
    if args.video_ids:
        wanted = [v.strip() for v in args.video_ids.split(",") if v.strip()]
        if not wanted:
            raise SystemExit("ERROR: --video-ids has no video IDs in it.")
        missing = [v for v in wanted if v not in files]
        if missing:
            raise SystemExit(f"ERROR: no existing transcript for: {', '.join(missing)}. "
                             f"Regeneration only rebuilds transcripts that already exist.")
        return [(v, files[v]) for v in dict.fromkeys(wanted)]
    if not args.limit:
        raise SystemExit("ERROR: --regenerate needs --video-ids or --limit.")
    return list(files.items())[args.offset:args.offset + args.limit]


def fetch_video_details(video_ids):
    """videos.list details (snippet, status) for the given IDs, 50 per request (1 quota unit each).
    IDs YouTube does not return (deleted or private to this account) are simply absent."""
    youtube = build_youtube()
    videos = []
    for i in range(0, len(video_ids), 50):
        response = youtube.videos().list(part='snippet,status', id=','.join(video_ids[i:i + 50])).execute()
        videos.extend(response.get('items', []))
    return videos


def regenerate_transcripts(args, selected, videos, failed=None):
    """Rebuild the transcripts of `selected` [(video_id, path)] with the current generator and overwrite
    each existing file in place. A video that is no longer public, has no usable captions, or whose
    description still has a template placeholder leaves its file untouched."""
    by_id = {get_id(v): v for v in videos}
    regenerated = []
    # Videos that were tried and kept their old file; the caller may pass a list to receive them.
    failed = [] if failed is None else failed
    for i, (video_id, path) in enumerate(selected):
        video = by_id.get(video_id)
        if video is None:
            print(f"Skipping video {video_id} because YouTube did not return it; its transcript is left as it is.")
            continue
        reason = not_public_reason(video)
        if reason:
            print(f"Skipping video {video_id} because {reason}; its transcript is left as it is.")
            continue
        placeholder = find_placeholder(video['snippet'].get('description', ''))
        if placeholder:
            print(f"Skipping video {video_id} because its description still has a template placeholder.")
            continue

        print(f"Regenerating video {i+1}/{len(selected)}: {video_id}")
        try:
            transcript_text, timestamped_text = get_transcript(video_id)
            if not transcript_text:
                print(f"Skipping video {video_id} due to transcript issues; its transcript is left as it is.")
                continue
            video['transcript'] = transcript_text
            video['timestamped'] = timestamped_text
            write_markdown(args, video, filename=path, regenerating=True)
            regenerated.append(video)
        except captions_api.QuotaExhausted as e:
            print(f"STOPPING EARLY: {e}")
            print(f"{len(regenerated)} transcripts regenerated; run the rest after the quota resets.")
            break
        except captions_api.CaptionsAuthError:
            raise
        except DegradedRegeneration as e:
            print(f"Skipping video {video_id}: {e}; its transcript is left as it is.")
            failed.append(video_id)
        except Exception as e:
            if is_openai_setup_error(e):
                # Every remaining video would fail the same way after its captions (250 units) were fetched.
                raise OpenAISetupError(f"OpenAI refused the request for video {video_id} ({type(e).__name__}); "
                                       f"check OPENAI_API_KEY, its access and credit, and MODEL. "
                                       f"{len(regenerated)} transcripts were regenerated before it.") from e
            # One video's OpenAI or YouTube error must not discard the rest of the batch. Only the
            # video ID and the error type are logged, never the title or the response.
            print(f"Failed to regenerate video {video_id} ({type(e).__name__}); its transcript is left as it is.")
            failed.append(video_id)

        if i < len(selected) - 1:
            delay = random.uniform(10, 30)
            print(f"Waiting {delay:.1f} seconds before next video...")
            time.sleep(delay)
    if failed:
        print(f"{len(failed)} videos were not regenerated and keep their old file: {', '.join(failed)}. "
              f"Rerun them with --video-ids=...")
    return regenerated


# YouTube cuts titles at 100 characters, so a longer title is stored (and returned by the API) truncated.
YOUTUBE_TITLE_LIMIT = 100
# A title completed from the description is cut here (at a word boundary), and the filename slug is
# capped separately, so the filename always stays well under the 255 byte limit.
MAX_COMPLETED_TITLE_CHARS = 150
MAX_SLUG_CHARS = 120
# Added to a title that is cut at the limit and cannot be completed.
TRUNCATION_MARK = "\u2026"
# Videos whose truncated title has already been warned about in this run.
_warned_truncated_titles = set()


def title_looks_finished(title, description):
    """True when a title that is exactly at YouTube's limit is still clearly complete: it ends in closing
    or final punctuation (. ! ? ) ] } or a quote), or the description has the whole title at the end of a
    line, or followed by . ! or ? and then whitespace or the end of the line. A title cut at a space
    ("...how to monitor your") is followed by more words in the description, and one cut before ".js", ".1"
    or ".com" by a dot and a letter or digit, so neither counts. Known limit: a cut that falls just before
    a ? ! or . in the middle of a title cannot be told from a finished title."""
    if title.endswith(tuple(".!?)]}\"'\u201d\u00bb")):
        return True
    pattern = re.escape(title) + r"(?=[ \t\r]*(?:$|[.!?](?:\s|$)))"
    return re.search(pattern, description, flags=re.IGNORECASE | re.MULTILINE) is not None


def video_title(video):
    """The clean title of a video. YouTube cuts a stored title at its 100 character limit
    ("...AI Driven Operatio"), but a title of exactly 100 characters can also be complete. A title at the
    limit (counted after unescaping HTML entities such as &amp;) is completed from the first line of the
    description when that starts with the title and continues it. Otherwise it is left as it is when
    title_looks_finished says so, and marked with an ellipsis, with one warning per video, when it may be
    cut."""
    raw = video['snippet']['title'] or ""
    title = clean_title(raw)
    if len(html.unescape(raw)) != YOUTUBE_TITLE_LIMIT:
        return title
    description = video['snippet'].get('description') or ""
    first_line = next((clean_title(line) for line in description.splitlines() if line.strip()), "")
    if len(first_line) > len(title) and first_line.lower().startswith(title.lower()):
        return truncate_at_word(first_line, MAX_COMPLETED_TITLE_CHARS)
    if title_looks_finished(title, description):
        return title
    video_id = get_id(video)
    if video_id not in _warned_truncated_titles:
        _warned_truncated_titles.add(video_id)
        print(f"WARNING: the title of video {video_id} is {len(raw)} characters, YouTube's limit, so it may be "
              f"truncated and no first line of the description completes it: {title}")
    return title if title.endswith(TRUNCATION_MARK) else title + TRUNCATION_MARK


def truncate_at_word(text, limit):
    """`text` cut to at most `limit` characters at a word boundary."""
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-\u2013\u2014") or text[:limit]


REPEATABLE_LINE_MIN_CHARS = 10


def dedupe_description(description):
    """Drop lines that repeat an earlier line of the description (YouTube's default footer often
    repeats a "Thanks for watching!" the author already wrote). Short lines, such as "---" or
    "0:00 Intro", lines with no letter or digit, and blank lines are kept."""
    seen, kept = set(), []
    for line in (description or "").splitlines():
        key = " ".join(line.split())
        # Lines without a letter or digit (markdown rules such as "----------") are layout, not text.
        if len(key) >= REPEATABLE_LINE_MIN_CHARS and any(ch.isalnum() for ch in key):
            if key in seen:
                continue
            seen.add(key)
        kept.append(line)
    # Removing a line can leave a run of blank lines behind.
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept))


# Personal contact links (a speaker's LinkedIn, X, Mastodon, GitHub profile or own site) are not copied
# from the description into the transcript. Links to Grafana's own accounts, products, docs, blogs,
# repositories and other content are kept.
OFFICIAL_HANDLES = {"grafana", "grafanalabs", "grafana-labs", "grafana_labs", "grafanacon", "k6_io", "k6io",
                    "grafana_k6", "grafanak6", "grafana-community", "grafanacommunity"}
# Open source projects' own accounts that descriptions link to; they are not a person's profile.
PROJECT_HANDLES = {"open-telemetry", "opentelemetry", "otel", "prometheus", "prometheusio", "prometheus-community",
                   "kubernetes", "kubernetesio", "cncf", "cloud-native-computing-foundation", "ebpf-io", "ebpfio",
                   "cilium", "jaegertracing", "fluent", "envoyproxy", "argoproj", "helm", "golang", "nodejs",
                   "python", "rust-lang", "github"}
CONTACT_HEADING = re.compile(
    r"^\s*(?:contact|contacto|contato|contacts|contactos|connect with)\b[^:\n]*:\s*$",
    re.IGNORECASE)
URL_PATTERN = re.compile(r"https?://[^\s<>\"')\]]+")


def is_personal_link(url):
    """True for a link to a person's own social profile: LinkedIn /in/, an X/Twitter, Instagram, TikTok,
    Threads or Facebook account, a Mastodon or Bluesky profile, or a GitHub user (not a repository)
    that is not one of Grafana's own accounts or a known open source project's (PROJECT_HANDLES)."""
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower().split(":")[0]
    host = host[4:] if host.startswith("www.") else host
    parts = [p for p in parsed.path.split("/") if p]
    first = parts[0].lower().lstrip("@") if parts else ""
    if first in OFFICIAL_HANDLES or first in PROJECT_HANDLES:
        return False
    if host.endswith("linkedin.com"):
        return first in ("in", "pub")
    if host in ("x.com", "twitter.com", "instagram.com", "tiktok.com", "threads.net", "facebook.com",
                "mobile.twitter.com"):
        return bool(parts) and first not in ("hashtag", "search", "events", "i", "intent", "share", "explore")
    if host == "bsky.app":
        handle = parts[1].split(".")[0].lower() if len(parts) >= 2 else ""
        return parts[:1] == ["profile"] and bool(handle) and handle not in OFFICIAL_HANDLES | PROJECT_HANDLES
    if host == "github.com":
        return len(parts) == 1
    # Mastodon and similar: https://<instance>/@user
    return bool(parts) and parts[0].startswith("@") and len(parts) == 1


def is_official_link(url):
    """True for a link on a Grafana domain or to one of Grafana's own accounts or repositories."""
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower().split(":")[0]
    if host in ("grafana.com", "grafana.net", "k6.io") or host.endswith((".grafana.com", ".grafana.net", ".k6.io")):
        return True
    parts = [p for p in parsed.path.split("/") if p]
    return bool(parts) and parts[0].lower().lstrip("@") in OFFICIAL_HANDLES


def strip_personal_links(description):
    """The description without personal contact links. In a "Contact <name>:" block every link that is
    not Grafana's own is dropped (the block can hold a personal site, which no URL pattern recognises),
    and the heading goes too when nothing is left under it. Elsewhere a line that is only a label and a
    personal profile link is dropped, and a personal link inside other text is removed from it."""
    kept, block = [], None
    for line in (description or "").splitlines():
        if CONTACT_HEADING.match(line):
            block = [line]
            continue
        urls = [u.rstrip(".,;:!?") for u in URL_PATTERN.findall(line)]
        if block is not None:
            if urls:
                if all(is_official_link(u) for u in urls):
                    block.append(line)
                continue
            if len(block) > 1:
                kept.extend(block)
            block = None
        personal = [u for u in urls if is_personal_link(u)]
        if personal:
            for url in personal:
                line = line.replace(url, "")
            remainder = line.strip(" \t-*\u2022|:,")
            # What is left is only a label such as "LinkedIn:" or an emoji.
            if not URL_PATTERN.search(line) and len(remainder) <= 30 and not remainder.endswith((".", "!", "?")):
                continue
            line = re.sub(r"[ \t]{2,}", " ", line).rstrip()
        kept.append(line)
    if block is not None and len(block) > 1:
        kept.extend(block)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip("\n")


def public_description(video):
    """The description as it is written to the transcript and given to the model: duplicate lines and
    personal contact links removed."""
    return dedupe_description(strip_personal_links(video['snippet'].get('description', '')))


def clean_title(title):
    """Collapse the runs of spaces YouTube titles can carry ("02   Grafana   ObservabilityCON")."""
    return re.sub(r"\s+", " ", title or "").strip()


def file_for_video(args, video):
    """Determines a reasonable local filename for a given video.
    @param args: The command line arguments/user preferences
    @param video: The video object
    @return: A string containing a path to a slugified and dated filename
    """
    published = get_publish(video)
    
    if published == '':
        raise Exception("Could not find publish time for video")

    title = video_title(video)
    slug = slugify(title, max_length=MAX_SLUG_CHARS, word_boundary=True)
    filename = f"{args.path}/{published}-{slug}.md"
    return filename

MODEL = "gpt-4o-mini"

# Used by the summary, cleanup and chapter prompts so product names are spelled consistently.
GLOSSARY = """
Glossary of correct spellings (fix only obvious mishearings of these, for example "O Tel" or
"otel" -> OpenTelemetry/OTel, "Loci" -> Loki):
OpenTelemetry (OTel), OpAmp, Grafana, Grafana Alloy, Grafana Agent, Grafana Cloud, Grafana Labs,
Loki, Tempo, Mimir, Pyroscope, Beyla, OnCall, k6, Faro, Fleet Management, Prometheus, PromQL,
LogQL, TraceQL, Grafana Assistant, Grafana Mimir, Kubernetes, eBPF, GrafanaCON, ObservabilityCON,
Drilldown, Explore Logs, Alertmanager, Grafana Incident, Grafana Machine Learning, LGTM stack,
vParquet (vParquet2, vParquet3, vParquet4), MinIO, Memcached, Redis.
"""

CONTEXT_RULES = """
Use the video title and description (given below the instructions) for the show name, event date and the
spelling of speaker names. Never guess a spelling that is not in the title or description; if a
name is uncertain, leave it as it is heard.
"""

# The summary must not call a customer talk or a fireside chat a "community call", or invent a date.
EVENT_TYPE_RULES = """
Take the type of the event (for example community call, livestream, webinar, customer talk, fireside
chat, conference session) from the video title and description only. If they do not say what type of
event it is, do not name one: call it a video or a talk. Never state an event date, a show name or an
episode number that is not in the title or description.
"""

# Keep each cleanup request well inside the model's output limit.
CLEANUP_CHUNK_CHARS = 8000
# A cleanup that returns much less text than it was given has probably been truncated or summarised.
MIN_CLEANUP_RATIO = 0.6
# Put a [HH:MM:SS] marker in the chapter input at least this often.
TIMESTAMP_INTERVAL_SECONDS = 45
# Videos whose last [HH:MM:SS] marker is earlier than this are about a minute or two long: chapters
# and a cleaned-up copy would only repeat the raw transcript, so they are left out.
SHORT_VIDEO_SECONDS = 120
# Chapter titles that say nothing; the model is asked again and the chapter is dropped if it persists.
GENERIC_CHAPTER_TITLES = {"discussion", "conversation", "talk", "chat", "intro", "introduction",
                          "overview", "q&a", "qa", "outro", "conclusion"}


def format_timestamp(seconds):
    seconds = int(seconds)
    return f"{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"


def build_timestamped_text(entries, interval=TIMESTAMP_INTERVAL_SECONDS):
    """Join caption entries into text with a [HH:MM:SS] marker at least every `interval` seconds."""
    parts = []
    last_marker = None
    for entry in entries:
        text, start = entry["text"], entry["start"]
        if last_marker is None or start - last_marker >= interval:
            parts.append(f"\n[{format_timestamp(start)}] ")
            last_marker = start
        parts.append(text + " ")
    return "".join(parts).strip()


def chunk_text(text, limit=CLEANUP_CHUNK_CHARS):
    """Split text into chunks of at most `limit` characters, breaking on word boundaries."""
    chunks, current, size = [], [], 0
    for word in text.split():
        if size + len(word) + 1 > limit and current:
            chunks.append(" ".join(current))
            current, size = [], 0
        current.append(word)
        size += len(word) + 1
    if current:
        chunks.append(" ".join(current))
    return chunks


def video_context(video):
    return (
        f"Video title: {video_title(video)}\n"
        f"Description: {public_description(video)}"
    )


def chat(client, system, user, temperature):
    response = client.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        temperature=temperature,
    )
    return response.choices[0].message.content


# Speaker labels the cleanup may write at the start of a line: "**Marty:**", "**Marty**:", "- **Zack:**", or a
# plain "Marty: \"...\"" before a quote, "Speaker 1:", "Host:".
BOLD_LABEL = re.compile(r'^(\s*(?:[-*>]\s+)?)(?:\*\*|__)([^*_:\n]{1,40}?)(?::\s*(?:\*\*|__)|(?:\*\*|__)\s*:)\s*(.*)$')
# Role words match in any case; a name must be capitalised ("Marty", "Ed Welch"), so a sentence such as
# 'He said: "..."' is not taken for a label.
PLAIN_LABEL = re.compile(
    r'^(\s*(?:[-*>]\s+)?)((?i:speaker|host|guest|moderator|interviewer|audience(?: member)?)(?:\s*\d+)?'
    r'|[A-Z][\w.\'-]*(?:\s+[A-Z][\w.\'-]*){0,2}(?=:\s*["\u201c]))\s*:\s*(.*)$')
# An unquoted 'Marty: Hey, yeah!' could also be ordinary text ("Note: ..."), so it counts as a label only when
# two or more lines of the same chunk start that way, the shape of a dialogue the cleanup wrote.
UNQUOTED_NAME_LABEL = re.compile(r"^(\s*(?:[-*>]\s+)?)([A-Z][\w.'-]*(?:\s+[A-Z][\w.'-]*){0,2}):\s+(\S.*)$")
# Lead words that start ordinary text with a colon, never a speaker's name.
NOT_SPEAKER_NAMES = {"note", "tip", "example", "examples", "step", "warning", "important", "update", "summary",
                     "topics", "agenda", "question", "answer", "reminder", "bonus", "spoiler", "fun fact", "pro tip"}
MARKDOWN_HEADING = re.compile(r"^\s*#{1,6}\s+(.*?)\s*#*\s*$")
QUOTED = re.compile(r'^["\u201c](.*)["\u201d]$')


def normalized_words(text):
    return " ".join(re.sub(r"[^\w]+", " ", text.lower()).split())


def label_in_source(label, source):
    """True when the source text itself labels a speaker this way ("MARTY:" or ">> Marty")."""
    name = re.escape(" ".join(label.split()))
    return re.search(rf"(?:^|[\s>])(?:>>\s*)?{name}\s*:", source, re.IGNORECASE) is not None or \
        re.search(rf">>\s*{name}\b", source, re.IGNORECASE) is not None


def lower_first_word(text):
    """`text` with its first letter lowercased, unless the first word is "I" (I'm, I'll...) or has
    another capital (TraceQL, OTel), so it can follow a name and a comma."""
    first = text.split(" ", 1)[0]
    if not first or first == "I" or first.startswith("I'") or first.startswith("I\u2019") or \
            any(ch.isupper() for ch in first[1:]):
        return text
    return text[0].lower() + text[1:]


def remove_invented_structure(cleaned, source):
    """Remove the speaker labels and headings the cleanup added that are not in `source`.

    YouTube captions do not say who is speaking, so a label such as "**Zack:**" is a guess that can
    turn the host addressing Zack into a quote from him. A label is kept only when the source has it.
    The text after a removed label is kept, without the quotation marks the label came with. When the
    source has the label's words spoken right before that text ("Zack do you want to add a link"), they
    were said there, so they stay as plain words: "Zack, do you want to add a link". A heading is kept
    as plain text when its words are in the source, and dropped when the cleanup made it up."""
    source_words = f" {normalized_words(source)} "
    def unquoted_label(line):
        match = UNQUOTED_NAME_LABEL.match(line)
        if not match or BOLD_LABEL.match(line) or PLAIN_LABEL.match(line):
            return None
        return None if match.group(2).lower() in NOT_SPEAKER_NAMES else match

    dialogue = sum(1 for line in cleaned.splitlines() if unquoted_label(line)) >= 2
    lines = []
    for line in cleaned.splitlines():
        heading = MARKDOWN_HEADING.match(line)
        if heading:
            words = normalized_words(heading.group(1).replace("**", ""))
            if words and f" {words} " in source_words:
                lines.append(heading.group(1))
            continue
        match = BOLD_LABEL.match(line) or PLAIN_LABEL.match(line) or (dialogue and unquoted_label(line))
        if match and not label_in_source(match.group(2), source):
            prefix, rest = match.group(1), match.group(3).strip()
            quoted = QUOTED.match(rest)
            if quoted:
                rest = quoted.group(1).strip()
            label = match.group(2).strip()
            spoken = normalized_words(f"{label} {' '.join(rest.split()[:3])}")
            if rest and f" {spoken} " in source_words:
                rest = f"{label}, {lower_first_word(rest)}"
            line = f"{prefix}{rest}"
            if not rest:
                continue
        lines.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def openai_cleanup(video, transcript, video_id, clean=True):
    """
    Take a messy raw YouTube transcript and return a summary + a cleaned up version.
    This only works if OPENAI_API_KEY is set in the environment.
    @param video: The video object (title and description give context)
    @param transcript: The raw transcript of a YouTube video, as plain text
    @param clean: False to only summarise (the cleaned copy would be thrown away, so skip its calls)
    @return: A list containing the summary of the video and the cleaned up transcript
    """
    if openai_key == "":
        print("No OpenAI API key found in .env file; skipping summary and cleanup.")
        return ["Summary not available", None]

    client = openai.OpenAI(api_key=openai_key)
    context = video_context(video)

    summarize_pls = f"""
    You will be given the transcript of a Grafana Labs video.
    Write a summary of 3 to 5 sentences that names the show or event when the title or description
    does, the speakers with their roles (only where the transcript, title or description gives them),
    the Grafana and open source projects and features discussed, and the key takeaways. Then add a
    final line starting with "Topics:" followed by a comma-separated list of the main topics.
    {EVENT_TYPE_RULES}
    {CONTEXT_RULES}
    {GLOSSARY}
    {context}
    """

    print(f"Summarizing transcript for video {video_id}")
    summary = chat(client, summarize_pls, transcript, temperature=0.3)

    if not clean:
        return [summary, None]

    cleanup_transcript_prompt = f"""
    You will be given part of a messy transcript of a Grafana Labs video. It has few sentence breaks, indications of music, and filler words. Clean it up into
    logical sentences and paragraphs.

    Output markdown text; you may use markdown formatting for emphasis, bold, bulleting, and so on.

    Stay as close to the original transcript as possible but make it more readable. Do not
    interpret, summarise, add, or remove any words unless they are filler words. Fix only obvious
    mishearings of product and project names. Output the whole part you were given and nothing else.

    The transcript does not say who is speaking. Do not add speaker labels or names (such as
    "**Marty:**" or "Host:"), do not put anyone's words in quotation marks as theirs, and do not add
    headings. When someone is addressed by name ("Zack, do you want to add a link?"), keep the name
    where it was said; it does not mean that person is speaking. Keep a speaker label only where the
    transcript itself has one.
    {CONTEXT_RULES}
    {GLOSSARY}
    {context}
    """

    print(f"Cleaning up transcript for video {video_id}")
    cleaned_chunks = []
    for chunk in chunk_text(transcript):
        cleaned = chat(client, cleanup_transcript_prompt, chunk, temperature=0.1)
        if len(cleaned) < MIN_CLEANUP_RATIO * len(chunk):
            print(f"Cleanup of a chunk of {video_id} looks truncated; retrying once.")
            cleaned = chat(client, cleanup_transcript_prompt, chunk, temperature=0.1)
            if len(cleaned) < MIN_CLEANUP_RATIO * len(chunk):
                # Summarised text must not be presented as the verbatim transcript.
                print(f"WARNING: cleanup of a chunk of {video_id} is still much shorter than its input; "
                      f"falling back to the raw transcript only.")
                return [summary, None]
        cleaned_chunks.append(remove_invented_structure(cleaned, chunk))

    return [summary, "\n\n".join(cleaned_chunks)]


def valid_chapters(chapters, timestamped):
    """Keep only chapter lines whose timestamp appears in the input and that strictly increase."""
    allowed = set(re.findall(r"\[(\d\d:\d\d:\d\d)\]", timestamped))
    allowed.add("00:00:00")
    kept, last = [], -1
    for line in chapters.splitlines():
        line = re.sub(r"^\s*\[(\d\d:\d\d:\d\d)\]", r"\1", line)
        match = re.match(r"^\s*(\d\d):(\d\d):(\d\d)\s+\S", line)
        if not match:
            continue
        stamp = ":".join(match.groups())
        seconds = int(match.group(1)) * 3600 + int(match.group(2)) * 60 + int(match.group(3))
        if stamp in allowed and seconds > last:
            kept.append(line.strip())
            last = seconds
    return "\n".join(kept) or None


def split_windows(timestamped, count):
    """Split marker-annotated text into `count` windows of roughly equal duration.
    Returns a list of (first marker in the window, window text)."""
    pieces = re.split(r"(?=\[\d\d:\d\d:\d\d\] )", timestamped)
    pieces = [p for p in pieces if p.strip()]
    marked = [(p[1:9], p) for p in pieces if p.startswith("[")]
    if not marked:
        return []
    def secs(stamp):
        h, m, s = stamp.split(":")
        return int(h) * 3600 + int(m) * 60 + int(s)
    total = secs(marked[-1][0]) + 1
    windows = [[] for _ in range(count)]
    for stamp, text in marked:
        windows[min(count - 1, secs(stamp) * count // total)].append((stamp, text))
    return [(w[0][0], " ".join(t for _, t in w)) for w in windows if w]


def timestamp_seconds(stamp):
    parts = [int(p) for p in stamp.split(":")]
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + part
    return seconds


def last_marker_seconds(timestamped):
    markers = re.findall(r"\[(\d\d:\d\d:\d\d)\]", timestamped or "")
    return timestamp_seconds(markers[-1]) if markers else 0


def is_short_video(timestamped):
    if not re.search(r"\[\d\d:\d\d:\d\d\]", timestamped or ""):
        return False  # No timing information, so no way to tell.
    return last_marker_seconds(timestamped) < SHORT_VIDEO_SECONDS


# YouTube needs at least this many chapters, the first at 00:00:00, to show them.
MIN_CHAPTERS = 3


def chapter_key(title):
    """Compare chapter titles ignoring case, spacing and punctuation, but keeping letters of any script and
    the symbols that make a title different ("C++", "C#" and "C" are three titles, "Tempo 2.0" and "Tempo 20"
    are two)."""
    key = re.sub(r"[^\w+#.]|_", "", title.casefold())
    return re.sub(r"(?<!\d)\.|\.(?!\d)", "", key)


def is_generic_title(title):
    return re.sub(r"[^a-z&]", "", title.lower()) in GENERIC_CHAPTER_TITLES


DESCRIPTION_CHAPTER = re.compile(
    r"^\s*(?:[-*\u2022]\s*)?[\[(]?((?:\d{1,2}:)?\d{1,2}:\d\d)[\])]?\s*[-\u2013\u2014:|]?\s*(\S.*?)\s*$")


def description_chapters(description):
    """Human-written chapters from a video description, as "HH:MM:SS Title" lines, or None.

    Follows YouTube's own rules for chapters: at least three, starting at 0:00, increasing."""
    entries, last = [], -1
    for line in (description or "").splitlines():
        match = DESCRIPTION_CHAPTER.match(line)
        if not match:
            continue
        seconds = timestamp_seconds(match.group(1))
        if seconds <= last:
            continue
        entries.append((seconds, match.group(2)))
        last = seconds
    if len(entries) < MIN_CHAPTERS or entries[0][0] != 0:
        return None
    return "\n".join(f"{format_timestamp(sec)} {title}" for sec, title in entries)


def create_chapters(video, timestamped, video_id):
    """
    Create timestamps and chapters for a YouTube video transcript.
    The transcript is split into equal time windows (about 10 per hour, at least MIN_CHAPTERS + 1) and the model
    names one chapter per window, so the chapters cover the whole video.
    @param video: The video object (title and description give context)
    @param timestamped: The transcript with [HH:MM:SS] markers
    @param video_id: The YouTube video ID
    @return: A string containing formatted timestamps and chapters
    """
    if is_short_video(timestamped):
        print(f"Video {video_id} is very short; skipping chapters.")
        return None

    human = description_chapters(video['snippet'].get('description', ''))
    if human:
        print(f"Using the chapters from the description of video {video_id}.")
        return human

    if openai_key == "":
        print("No OpenAI API key found in .env file; skipping chapter creation.")
        return "Chapters not available"

    client = openai.OpenAI(api_key=openai_key)

    markers = re.findall(r"\[(\d\d):(\d\d):(\d\d)\]", timestamped)
    hours = (int(markers[-1][0]) * 3600 + int(markers[-1][1]) * 60 + int(markers[-1][2])) / 3600 if markers else 0
    # One more window than the minimum, so one dropped window does not discard every chapter of a short video.
    count = max(MIN_CHAPTERS + 1, round(10 * hours))

    chapter_prompt = f"""
    This is one part of a transcript of a Grafana Labs video. It
    contains [HH:MM:SS] markers. Write the title of ONE YouTube chapter for the main topic of this
    part, and the timestamp where that topic starts.

    Rules:
    - The timestamp must be one of the [HH:MM:SS] markers in this part. Never invent one.
    - The title is a short, searchable sentence-case phrase that says what is being discussed.
    - Never use a generic title such as "Discussion", "Introduction" or "Overview"; name the topic.
    - Never repeat the title of an earlier chapter; name what is different in this part.
    - Output one line only, in the form: HH:MM:SS Title
    {CONTEXT_RULES}
    {GLOSSARY}
    {video_context(video)}
    """

    print(f"Creating chapters for video {video_id}")
    lines = []
    used = {}
    first_window_kept = False
    for index, (first_marker, text) in enumerate(split_windows(timestamped, count)):
        line = None
        rejected = None
        for attempt in range(2):
            prompt = chapter_prompt
            if used:
                prompt += "\nTitles of the earlier chapters (do not repeat any): " + "; ".join(used.values())
            if rejected:
                prompt += (f"\nYou answered {rejected!r}, which is generic or repeats an earlier chapter. "
                           f"Choose a different title that names what is said in this part.")
            candidate = valid_chapters(chat(client, prompt, text, temperature=0.1), text)
            if candidate:
                first = candidate.splitlines()[0]
                if index > 0 and first.startswith("00:00:00"):
                    # valid_chapters always allows 00:00:00, but only the first window can start there;
                    # keep the chapter at the start of its own window instead of losing it behind the Intro.
                    first = first_marker + first[8:]
                title = first.split(" ", 1)[1]
                if not is_generic_title(title) and chapter_key(title) not in used:
                    line = first
                    used[chapter_key(title)] = title
                    break
                rejected = title
        # No usable title: drop the chapter rather than write "Discussion" or repeat an earlier title
        # (the earlier chapter then simply runs on over this part).
        if line is not None:
            lines.append(line)
            if index == 0:
                first_window_kept = True
    if lines and first_window_kept:
        # The first chapter always starts at 00:00:00 for YouTube.
        lines[0] = "00:00:00" + lines[0][8:]
    elif lines:
        # The opening has no chapter of its own. A neutral first chapter keeps the list starting at 00:00:00
        # without giving a later chapter's title to the start of the video.
        lines.insert(0, "00:00:00 Intro")
    chapters = valid_chapters("\n".join(lines), timestamped)
    # YouTube only shows chapters when there are at least three; dropping repeated or generic titles can
    # leave fewer, and then no chapters are better than a list YouTube ignores.
    if not chapters or len(chapters.splitlines()) < MIN_CHAPTERS:
        return "Chapters not available"
    return chapters


class DegradedRegeneration(Exception):
    """The regenerated text is worse than what the existing file already has."""


class OpenAISetupError(Exception):
    """OpenAI refuses every request (bad or revoked key, no access, unknown model, no credit), so going on
    would spend YouTube quota on each remaining video for nothing."""


# transcripts.py exits with this when a regeneration batch finished but some videos kept their old file, so
# the workflow can still open the PR with the rest and then fail the job.
PARTIAL_FAILURE_EXIT = 3


def is_openai_setup_error(error):
    """True for an OpenAI error that every later request would hit too, as opposed to one video's problem."""
    if isinstance(error, (openai.AuthenticationError, openai.PermissionDeniedError, openai.NotFoundError)):
        return True
    return isinstance(error, openai.RateLimitError) and getattr(error, "code", None) == "insufficient_quota"


RAW_HEADING = "## Raw YouTube Transcript"


def degraded_reason(existing, summary, cleaned_up, chapters, transcript, short):
    """Why replacing `existing` (the current file text) with this result would lose content, or None.
    A failed OpenAI call falls back to a placeholder summary, no cleaned text or "Chapters not available";
    none of those may replace a good section."""
    before_raw = existing.split(RAW_HEADING)[0]
    old_summary = before_raw.split("## Summary", 1)[1] if "## Summary" in before_raw else ""
    if summary == "Summary not available" and old_summary.strip() and "Summary not available" not in old_summary:
        return "the new summary is the 'Summary not available' fallback"
    if "## Chapters" in before_raw and not short and (not chapters or chapters == "Chapters not available"):
        return "the existing chapters would be lost"
    # Cleaned text is about as long as the raw transcript, while the summary and chapters are short, so a long
    # text after "## Summary" means the file has cleaned text that the new result lacks. A file without the raw
    # transcript heading is the old format ("Transcript: <raw text>"), which never had cleaned text.
    if RAW_HEADING in existing and "## Summary" in before_raw and not cleaned_up and not short:
        after_summary = before_raw.split("## Summary", 1)[1]
        if len(after_summary) > 0.5 * len(transcript):
            return "the existing cleaned-up text would be lost"
    return None


def write_markdown(args, video, filename=None, regenerating=False):
    """Write the transcript file; `filename` overrides the derived name (regeneration keeps the
    existing file's name so links to it do not break). With `regenerating`, a result that is worse than
    the existing file raises DegradedRegeneration and the file is left untouched."""
    video_id = get_id(video)
    
    if video_id == '':
        print("Could not write markdown for a video without an ID.")
        return 

    published = get_publish(video)
    title = video_title(video)
    description = public_description(video)
    transcript = video.get('transcript', '')

    if transcript == '':
        print(f"Skipping video {video_id} because it has no transcript.")
        return 

    url = f"https://www.youtube.com/watch?v={video_id}"

    filename = filename or file_for_video(args, video)
    timestamped = video.get('timestamped', transcript)
    short = is_short_video(timestamped)
    # A cleaned copy of a one-minute video just repeats the raw transcript, so do not pay for one.
    [summary, cleaned_up] = openai_cleanup(video, transcript, video_id, clean=not short)
    if short:
        cleaned_up = None
    chapters = create_chapters(video, timestamped, video_id)

    if regenerating and os.path.exists(filename):
        with open(filename, encoding="utf-8") as existing_file:
            reason = degraded_reason(existing_file.read(), summary, cleaned_up, chapters, transcript, short)
        if reason:
            raise DegradedRegeneration(reason)

    # Write to a temp file in the same directory and rename it into place: dedupe on the video ID means a
    # partial file left by a crash would block the video for good.
    temp_name = f"{filename}.tmp"
    try:
        with open(temp_name, "w", encoding="utf-8") as file:
            file.write(f"# {title}\n\n")
            file.write(f"Published on {published}\n\n")
            file.write(f"## Description\n\n{description}\n\n")
            file.write(f"URL: {url}\n\n")
    
            file.write("## Summary\n\n") 
            file.write(f"{summary}\n\n")
        
            if chapters:
                file.write("## Chapters\n\n")
                file.write(f"{chapters}\n\n")
        
            if cleaned_up:
                # Don't write a heading because OpenAI was instructed to output markdown.
                file.write(f"{cleaned_up}\n\n")

            # TODO: if we're happy with OpenAI output, this is extraneous and can go.
            # The YouTube transcripts are uhm ah well excessively uhm ah accurate.
            file.write("## Raw YouTube Transcript\n\n")
            file.write(f"{transcript}\n\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp_name, filename)
    except BaseException:
        # Leave no half-written temp file behind; the existing transcript (if any) is untouched.
        with contextlib.suppress(OSError):
            os.remove(temp_name)
        raise

    print(f"Successfully wrote transcript for video {video_id} to {filename}")

SKIPPED_CAPTION_TEXT = ['[Music]', '[Applause]', '[Laughter]']


def entries_to_transcript(transcript, video_id):
    """Turn caption entries ([{"text", "start"}, ...]) from either source into the plain transcript
    text and the text with [HH:MM:SS] markers, or (None, None) if there is too little usable text."""
    # Validate transcript structure
    if not transcript or not isinstance(transcript, list):
        print(f"Invalid transcript format for video {video_id}")
        return None, None

    # Safely extract and clean text
    text_parts = []
    kept_entries = []
    for entry in transcript:
        if isinstance(entry, dict) and 'text' in entry:
            text = entry['text']
            if text and isinstance(text, str):
                text = text.strip()
                # Filter out common non-content entries
                if text and text not in SKIPPED_CAPTION_TEXT:
                    text_parts.append(text)
                    kept_entries.append({'text': text, 'start': float(entry.get('start', 0))})

    if not text_parts:
        print(f"No valid text found in transcript for video {video_id}")
        return None, None

    full_text = ' '.join(text_parts)

    # Minimum length validation
    if len(full_text.strip()) < 50:
        print(f"Transcript too short for video {video_id}: {len(full_text)} characters")
        return None, None

    return full_text, build_timestamped_text(kept_entries)


def get_transcript(video_id):
    """Fetch a transcript from the official captions API when OAuth credentials are configured,
    otherwise from the unofficial youtube_transcript_api. Returns (text, timestamped) or (None, None).
    Raises captions_api.QuotaExhausted when the official API's quota budget is spent."""
    client = get_captions_client()
    if client is None:
        return get_video_transcript_with_retry(video_id)
    entries = client.fetch_entries(video_id)
    if entries is None:
        return None, None
    return entries_to_transcript(entries, video_id)


def get_video_transcript_with_retry(video_id, max_retries=3):
    """
    Fetch transcript with retry logic and exponential backoff.
    Uses the new youtube-transcript-api 1.x API with fallback to deprecated static methods.
    Returns a tuple of the plain transcript text and the text with [HH:MM:SS] markers,
    or (None, None) if unavailable.
    """
    for attempt in range(max_retries):
        try:
            # Try new API first (youtube-transcript-api 1.x)
            try:
                transcript_api = YouTubeTranscriptApi()
                fetched_transcript = transcript_api.fetch(
                    video_id, 
                    languages=['en', 'es', 'fr', 'de', 'ja']  # Fixed 'jp' to 'ja'
                )
                # Convert to the old format (list of dicts)
                transcript = fetched_transcript.to_raw_data()
                
            except (AttributeError, TypeError):
                # Fallback to deprecated static method if new API isn't available
                print(f"Using deprecated static API for video {video_id}")
                transcript = YouTubeTranscriptApi.get_transcript(
                    video_id, 
                    languages=('en', 'es', 'fr', 'de', 'ja')
                )
            
            return entries_to_transcript(transcript, video_id)

        except TranscriptsDisabled:
            print(f"Transcripts are disabled for video {video_id}")
            return None, None
        except NoTranscriptFound:
            print(f"No transcript found for video {video_id}")
            return None, None
        except VideoUnavailable:
            print(f"Video {video_id} is unavailable")
            return None, None
        except Exception as e:
            if attempt < max_retries - 1:
                # Exponential backoff with jitter
                wait_time = (2 ** attempt) + random.uniform(0, 1)
                print(f"Attempt {attempt + 1} failed for video {video_id}. Retrying in {wait_time:.1f}s... Error: {str(e)}")
                time.sleep(wait_time)
            else:
                print(f"All {max_retries} attempts failed for video {video_id}: {str(e)}")
                return None, None
    
    return None, None

def main_regenerate(args):
    if not openai_key:
        # Without OpenAI the file would be overwritten with "Summary not available".
        raise SystemExit("ERROR: --regenerate needs OPENAI_API_KEY; without it every summary and cleanup "
                         "would be replaced by a placeholder.")
    selected = select_regeneration(args, existing_files_by_id(args.path))
    print(f"Regenerating {len(selected)} existing transcripts.")
    videos = fetch_video_details([v for v, _ in selected])
    failed = []
    regenerated = regenerate_transcripts(args, selected, videos, failed)
    print(f"Done: {len(regenerated)} of {len(selected)} transcripts regenerated.")
    write_step_summary(len(selected), regenerated, failed)
    if failed:
        return PARTIAL_FAILURE_EXIT
    return 0


def write_step_summary(selected_count, regenerated, failed):
    """In GitHub Actions, list the regeneration result in the job summary (video IDs only)."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as summary:
        summary.write(f"### Regeneration\n{len(regenerated)} of {selected_count} transcripts regenerated.\n")
        if failed:
            summary.write(f"Not regenerated (old file kept; rerun with `--video-ids=`): "
                          f"`{','.join(failed)}`\n")


def main(args):
    # Add initial delay to let API "cool down"
    initial_delay = random.uniform(5, 15)
    print(f"Starting with {initial_delay:.1f} second delay to avoid rate limiting...")
    time.sleep(initial_delay)
    
    if getattr(args, 'regenerate', False):
        return main_regenerate(args)

    videos_to_transcribe = []

    if args.playlist:
        print("Fetching playlist videos")
        playlist_videos = get_playlist_videos(args.playlist)
        videos_to_transcribe = videos_to_transcribe + playlist_videos
        print(f"Found {len(playlist_videos)} videos in playlist %s" % args.playlist)
        
        # Add delay between different API calls
        if args.channel:
            delay = random.uniform(10, 20)
            print(f"Waiting {delay:.1f} seconds before fetching channel videos...")
            time.sleep(delay)

    if args.channel:
        print("Fetching channel videos")
        channel_videos = get_channel_videos(args.channel, args.start, args.end)
        videos_to_transcribe = videos_to_transcribe + channel_videos
        print(f"Found {len(channel_videos)} videos in the specified date range.")

    known_ids = existing_video_ids(args.path)
    videos_to_transcribe = [v for v in videos_to_transcribe if not should_skip(args, v, known_ids)]
    print(f"Found {len(videos_to_transcribe)} videos to transcribe, after filtering out those that already have transcripts.")

    # The same video can come from both the playlist and the channel; it must not count twice toward --limit.
    seen_ids, unique = set(), []
    for v in videos_to_transcribe:
        if get_id(v) not in seen_ids:
            seen_ids.add(get_id(v))
            unique.append(v)
    videos_to_transcribe = unique

    if args.limit:
        videos_to_transcribe = videos_to_transcribe[:args.limit]
        print(f"Limiting to {args.limit} videos.")

    videos = fetch_transcripts(args, videos_to_transcribe)
    print("Done")

def build_parser():
    parser = argparse.ArgumentParser(
            prog='transcripts',
            description='Extracts Transcripts from YouTube and writes them as local markdown files')
    parser.add_argument('-c', '--channel', required=False,
                        help='YouTube Channel ID; defaults to Grafana', 
                        default='UCYCwgQAMm9sTJv0rgwQLCxw')
    parser.add_argument('-p', '--playlist', required=False,
                        help='YouTube Playlist ID; defaults to Grafana obscon playlist',
                        default=None)
                        # default='PLDGkOdUX1UjrEOz4fOB4UZW8m-hx8_mtb')
    parser.add_argument('-s', '--start', required=False,
                        help='Start date for videos; Must be in ISO 8601 format. defaults to 2025-01-01T00:00:00Z',
                        default='2025-01-01T00:00:00Z')
    parser.add_argument('-e', '--end', required=False,
                        help='End date for videos; Must be in ISO 8601 format. defaults to 2025-12-31T00:00:00Z',
                        default='2025-12-31T00:00:00Z')
    parser.add_argument('-d', '--path', 
                        help='Path to write markdown files to; defaults to current directory',
                        required=False, default='.')
    parser.add_argument('-l', '--limit', 
                        help='Limit the number of videos to transcribe; defaults to no limit',
                        required=False, default=None, type=int)
    parser.add_argument('--days', type=int, required=False, default=None,
                        help='Only videos published in the last N days (overrides --start and --end); '
                             'used by the weekly GitHub Actions run')
    parser.add_argument('--regenerate', action='store_true',
                        help='Rebuild transcripts that already exist, overwriting each file in place. '
                             'Needs --video-ids or --limit (oldest first by filename; --offset skips '
                             'the first N). Ignores --channel, --playlist, --start and --end.')
    parser.add_argument('--video-ids', required=False, default=None,
                        help='With --regenerate: comma-separated YouTube video IDs to rebuild')
    parser.add_argument('--offset', type=int, required=False, default=0,
                        help='With --regenerate and --limit: skip the first N transcripts (oldest first)')
    return parser


def validate_args(parser, args):
    """Reject option combinations that would silently do something other than what was asked."""
    if (args.video_ids or args.offset) and not args.regenerate:
        parser.error('--video-ids and --offset only work with --regenerate')
    if args.limit is not None and args.limit < 1:
        parser.error('--limit must be at least 1')
    if args.offset < 0:
        parser.error('--offset must not be negative')
    if args.regenerate:
        ignored = [flag for flag, dest in (('--days', 'days'), ('--start', 'start'), ('--end', 'end'),
                                           ('--channel', 'channel'), ('--playlist', 'playlist'))
                   if getattr(args, dest) != parser.get_default(dest)]
        if ignored:
            parser.error(f"--regenerate rebuilds existing transcripts and ignores {', '.join(ignored)}; "
                         f"remove them (select with --video-ids or --limit)")
        if args.video_ids and args.limit is not None:
            parser.error('--video-ids and --limit cannot be combined; use one to select videos')
        if args.video_ids and args.offset:
            parser.error('--offset only works with --limit')


def run_cli(argv=None):
    """Parse the command line, run, and return the process exit status: 0, PARTIAL_FAILURE_EXIT when a
    regeneration batch left some videos with their old file, or an error message (status 1)."""
    parser = build_parser()
    args = parser.parse_args(argv)
    validate_args(parser, args)

    if args.days is not None:
        now = datetime.now(timezone.utc)
        args.start = (now - timedelta(days=args.days)).strftime('%Y-%m-%dT%H:%M:%SZ')
        # A day ahead so a video published just now is included.
        args.end = (now + timedelta(days=1)).strftime('%Y-%m-%dT%H:%M:%SZ')

    try:
        return main(args) or 0
    except captions_api.CaptionsAuthError as e:
        return f"ERROR: {e}"
    except captions_api.QuotaExhausted as e:
        # Raised while listing videos, before any transcript was fetched.
        return f"ERROR: {e}"
    except OpenAISetupError as e:
        return f"ERROR: {e}"


if __name__ == "__main__":
    sys.exit(run_cli())
