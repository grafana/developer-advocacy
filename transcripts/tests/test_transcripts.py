import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import audit_public
import check_duplicates
import recurring_shows_index as rsi
import transcripts as t


def video(video_id="abc123DEF_-", title="A title", description="Plain description",
          published="2026-11-03T18:58:57Z", privacy="public"):
    return {"id": video_id, "status": {"privacyStatus": privacy},
            "snippet": {"title": title, "description": description, "publishedAt": published,
                        "liveBroadcastContent": "none"}}


def write_transcript(directory, name, video_id, body="text"):
    with open(os.path.join(directory, name), "w") as f:
        f.write(f"# T\n\nURL: https://www.youtube.com/watch?v={video_id}\n\n{body}\n")


class IndexFirstSentenceTests(unittest.TestCase):
    def test_abbreviation_periods_do_not_end_the_sentence(self):
        for title in (
            "Set up a new Grafana Cloud Account | Grafana for Beginners Ep. 5",
            "The AI Software Engineering Revolution, feat. Anthropic | Big Tent S3E9",
        ):
            summary = f"The show is titled {title} and was held on February 8, 2024. More text follows."
            self.assertEqual(
                rsi.one_line(summary),
                f"The show is titled {title} and was held on February 8, 2024.",
            )


class DirTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        self.args = argparse.Namespace(path=self.dir)


class DedupeByVideoIdTests(DirTestCase):
    def test_existing_ids_come_from_url_lines(self):
        write_transcript(self.dir, "2026-11-04T15:46:09Z-logs-overview-grafana-cloud.md", "2EG695XU2nE")
        self.assertEqual(t.existing_video_ids(self.dir), {"2EG695XU2nE"})

    def test_republished_video_with_new_time_and_title_is_skipped(self):
        write_transcript(self.dir, "2026-11-04T15:46:09Z-logs-overview-grafana-cloud.md", "2EG695XU2nE")
        republished = video("2EG695XU2nE", "Logs Overview | Grafana Cloud", published="2026-11-10T16:49:05Z")
        with mock.patch.object(t, "get_transcript") as get_transcript, \
                mock.patch.object(t, "write_markdown") as write:
            processed = t.fetch_transcripts(self.args, [republished])
        self.assertEqual(processed, [])
        get_transcript.assert_not_called()
        write.assert_not_called()

    def test_same_video_twice_in_one_run_is_written_once(self):
        with mock.patch.object(t, "get_transcript", return_value=("x" * 80, "[00:00:00] x")), \
                mock.patch.object(t, "write_markdown") as write, \
                mock.patch.object(t.time, "sleep"):
            t.fetch_transcripts(self.args, [video("one"), video("one", "Renamed")])
        self.assertEqual(write.call_count, 1)

    def test_new_video_is_processed(self):
        write_transcript(self.dir, "a.md", "other")
        with mock.patch.object(t, "get_transcript", return_value=("x" * 80, "[00:00:00] x")), \
                mock.patch.object(t, "write_markdown") as write:
            processed = t.fetch_transcripts(self.args, [video("fresh")])
        self.assertEqual(len(processed), 1)
        write.assert_called_once()


class RegenerateTests(DirTestCase):
    def setUp(self):
        super().setUp()
        write_transcript(self.dir, "2024-02-01T00:00:00Z-b.md", "bbb", "OLD B")
        write_transcript(self.dir, "2023-01-01T00:00:00Z-a.md", "aaa", "OLD A")
        write_transcript(self.dir, "2025-03-01T00:00:00Z-c.md", "ccc", "OLD C")
        self.args = argparse.Namespace(path=self.dir, video_ids=None, limit=None, offset=0)

    def test_limit_takes_the_oldest_by_filename(self):
        self.args.limit = 2
        selected = t.select_regeneration(self.args, t.existing_files_by_id(self.dir))
        self.assertEqual([v for v, _ in selected], ["aaa", "bbb"])

    def test_offset_continues_the_next_batch(self):
        self.args.limit, self.args.offset = 2, 2
        selected = t.select_regeneration(self.args, t.existing_files_by_id(self.dir))
        self.assertEqual([v for v, _ in selected], ["ccc"])

    def test_video_ids_pick_those_videos_without_duplicates(self):
        self.args.video_ids = "ccc, aaa,ccc"
        selected = t.select_regeneration(self.args, t.existing_files_by_id(self.dir))
        self.assertEqual([v for v, _ in selected], ["ccc", "aaa"])

    def test_unknown_id_is_an_error_and_a_selection_is_required(self):
        self.args.video_ids = "zzz"
        with self.assertRaises(SystemExit):
            t.select_regeneration(self.args, t.existing_files_by_id(self.dir))
        self.args.video_ids = None
        with self.assertRaises(SystemExit):
            t.select_regeneration(self.args, t.existing_files_by_id(self.dir))

    def regenerate(self, videos, ids, transcript=("new text " * 20, "[00:00:00] new text")):
        selected = [(i, t.existing_files_by_id(self.dir)[i]) for i in ids]
        with mock.patch.object(t.time, "sleep"), \
                mock.patch.object(t, "get_transcript", return_value=transcript), \
                mock.patch.object(t, "openai_cleanup", return_value=["NEW SUMMARY", None]), \
                mock.patch.object(t, "create_chapters", return_value=None):
            return t.regenerate_transcripts(self.args, selected, videos)

    def read(self, name):
        with open(os.path.join(self.dir, name)) as f:
            return f.read()

    def test_overwrites_the_existing_file_in_place_even_if_the_title_changed(self):
        done = self.regenerate([video("aaa", title="Retitled", published="2023-01-01T00:00:00Z")], ["aaa"])
        self.assertEqual(len(done), 1)
        self.assertIn("NEW SUMMARY", self.read("2023-01-01T00:00:00Z-a.md"))
        self.assertEqual(sorted(os.listdir(self.dir)),
                         ["2023-01-01T00:00:00Z-a.md", "2024-02-01T00:00:00Z-b.md", "2025-03-01T00:00:00Z-c.md"])
        self.assertIn("OLD B", self.read("2024-02-01T00:00:00Z-b.md"))
        self.assertEqual(list(t.existing_video_ids(self.dir)).count("aaa"), 1)

    def test_non_public_or_missing_or_captionless_videos_keep_their_file(self):
        self.assertEqual(self.regenerate([video("aaa", privacy="private")], ["aaa"]), [])
        self.assertEqual(self.regenerate([], ["aaa"]), [])
        self.assertEqual(self.regenerate([video("aaa")], ["aaa"], transcript=(None, None)), [])
        self.assertIn("OLD A", self.read("2023-01-01T00:00:00Z-a.md"))

    def test_stops_when_the_quota_budget_is_spent(self):
        selected = [(i, t.existing_files_by_id(self.dir)[i]) for i in ("aaa", "bbb")]
        with mock.patch.object(t.time, "sleep"), \
                mock.patch.object(t, "get_transcript", side_effect=t.captions_api.QuotaExhausted("budget")):
            done = t.regenerate_transcripts(self.args, selected, [video("aaa"), video("bbb")])
        self.assertEqual(done, [])
        self.assertIn("OLD A", self.read("2023-01-01T00:00:00Z-a.md"))

    def test_one_failing_video_does_not_discard_the_rest_of_the_batch(self):
        selected = [(i, t.existing_files_by_id(self.dir)[i]) for i in ("aaa", "bbb")]
        calls = []

        def cleanup(video, *a, **k):
            calls.append(get_video_id(video))
            if get_video_id(video) == "aaa":
                raise RuntimeError("OpenAI is down")
            return ["NEW SUMMARY", None]

        def get_video_id(v):
            return v["id"]

        with mock.patch.object(t.time, "sleep"), \
                mock.patch.object(t, "get_transcript", return_value=("new text " * 20, "[00:00:00] new text")), \
                mock.patch.object(t, "openai_cleanup", side_effect=cleanup), \
                mock.patch.object(t, "create_chapters", return_value=None):
            done = t.regenerate_transcripts(self.args, selected, [video("aaa"), video("bbb")])
        self.assertEqual(calls, ["aaa", "bbb"])
        self.assertEqual([get_video_id(v) for v in done], ["bbb"])
        self.assertIn("OLD A", self.read("2023-01-01T00:00:00Z-a.md"))
        self.assertIn("NEW SUMMARY", self.read("2024-02-01T00:00:00Z-b.md"))

    def test_a_degraded_result_does_not_replace_a_good_existing_file(self):
        good = ("# T\n\nURL: https://www.youtube.com/watch?v=aaa\n\n## Summary\n\nA real summary.\n\n"
                "## Chapters\n\n00:00:00 Intro\n\n" + "Cleaned text. " * 40 + "\n\n## Raw YouTube Transcript\n\nraw\n")
        path = os.path.join(self.dir, "2023-01-01T00:00:00Z-a.md")
        with open(path, "w") as f:
            f.write(good)
        transcript = ("word " * 120, "[00:00:00] " + "word " * 120)
        selected = [("aaa", path)]
        for summary, cleaned, chapters in (("Summary not available", "cleaned", "00:00:00 Intro"),
                                           ("New summary", "cleaned", "Chapters not available"),
                                           ("New summary", None, "00:00:00 Intro")):
            with mock.patch.object(t.time, "sleep"), \
                    mock.patch.object(t, "is_short_video", return_value=False), \
                    mock.patch.object(t, "get_transcript", return_value=transcript), \
                    mock.patch.object(t, "openai_cleanup", return_value=[summary, cleaned]), \
                    mock.patch.object(t, "create_chapters", return_value=chapters):
                done = t.regenerate_transcripts(self.args, selected, [video("aaa")])
            self.assertEqual(done, [], (summary, cleaned, chapters))
            self.assertEqual(self.read("2023-01-01T00:00:00Z-a.md"), good)

    def test_main_needs_openai_and_never_touches_files_without_it(self):
        self.args.limit = 1
        self.args.regenerate = True
        with mock.patch.object(t.time, "sleep"), mock.patch.object(t, "openai_key", ""):
            with self.assertRaises(SystemExit):
                t.main(self.args)
        self.assertIn("OLD A", self.read("2023-01-01T00:00:00Z-a.md"))

    def test_regenerated_files_pass_the_duplicate_check(self):
        self.regenerate([video("aaa", published="2023-01-01T00:00:00Z")], ["aaa"])
        self.assertEqual(check_duplicates.find_duplicates(self.dir), {})


class CommandLineTests(unittest.TestCase):
    def test_video_ids_accepts_an_id_that_starts_with_a_dash(self):
        # Real IDs can start with "-" (for example -bxMP9lbHG4); the "=" form keeps argparse from
        # reading them as an option, which is how the workflow and the README pass them.
        args = t.build_parser().parse_args(["--regenerate", "--video-ids=-bxMP9lbHG4,abc123DEF_-"])
        self.assertEqual(args.video_ids, "-bxMP9lbHG4,abc123DEF_-")

    def test_video_ids_with_a_space_before_a_leading_dash_is_rejected(self):
        # Documents why the "=" form is required.
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            t.build_parser().parse_args(["--regenerate", "--video-ids", "-bxMP9lbHG4"])


class ValidateArgsTests(unittest.TestCase):
    def check(self, *argv):
        parser = t.build_parser()
        args = parser.parse_args(list(argv))
        with mock.patch("sys.stderr"):
            t.validate_args(parser, args)

    def rejected(self, *argv):
        with self.assertRaises(SystemExit):
            self.check(*argv)

    def test_valid_regeneration_commands_are_accepted(self):
        self.check("--regenerate", "--video-ids=-bxMP9lbHG4")
        self.check("--regenerate", "--limit", "5", "--offset", "5")
        self.check("--days", "14")

    def test_regenerate_rejects_options_it_would_ignore(self):
        for extra in (["--days", "14"], ["--start", "2024-01-01T00:00:00Z"], ["--end", "2024-02-01T00:00:00Z"],
                      ["--channel", "UCother"], ["--playlist", "PLabc"]):
            self.rejected("--regenerate", "--limit", "5", *extra)

    def test_video_ids_cannot_be_combined_with_limit_or_offset(self):
        self.rejected("--regenerate", "--video-ids=abc", "--limit", "5")
        self.rejected("--regenerate", "--video-ids=abc", "--offset", "5")

    def test_negative_or_zero_numbers_are_rejected(self):
        self.rejected("--regenerate", "--limit", "-1")
        self.rejected("--regenerate", "--limit", "0")
        self.rejected("--regenerate", "--limit", "5", "--offset", "-2")

    def test_regenerate_only_options_need_regenerate(self):
        self.rejected("--video-ids=abc")
        self.rejected("--offset", "5")


class PublicOnlyTests(DirTestCase):
    def skipped(self, v):
        with mock.patch.object(t, "get_transcript") as get_transcript, \
                mock.patch("builtins.print") as printed:
            processed = t.fetch_transcripts(self.args, [v])
        get_transcript.assert_not_called()
        self.assertEqual(processed, [])
        return " ".join(str(c) for c in printed.call_args_list)

    def test_private_and_unlisted_videos_are_skipped_without_their_title(self):
        for privacy in ("private", "unlisted", "privacyStatusUnspecified"):
            log = self.skipped(video("secret1", "Secret Roadmap Title", privacy=privacy))
            self.assertIn("secret1", log)
            self.assertIn(privacy, log)
            self.assertNotIn("Secret Roadmap Title", log)

    def test_video_without_status_is_not_published(self):
        v = video("nostatus")
        del v["status"]
        self.assertIn("unknown", self.skipped(v))

    def test_upcoming_and_live_broadcasts_wait_until_they_air(self):
        for state in ("upcoming", "live"):
            v = video("stream1")
            v["snippet"]["liveBroadcastContent"] = state
            self.assertIn(state, self.skipped(v))

    def test_finished_public_video_is_processed(self):
        v = video("ok1")
        v["snippet"]["liveBroadcastContent"] = "none"
        with mock.patch.object(t, "get_transcript", return_value=("x" * 80, "[00:00:00] x")), \
                mock.patch.object(t, "write_markdown"):
            self.assertEqual(len(t.fetch_transcripts(self.args, [v])), 1)

    def test_video_lists_request_the_status_part(self):
        youtube = mock.Mock()
        youtube.playlistItems().list().execute.return_value = {
            "items": [{"contentDetails": {"videoId": "v1", "videoPublishedAt": "2026-11-05T00:00:00Z"},
                       "snippet": {"publishedAt": "2026-11-05T00:00:00Z"}}]}
        youtube.videos().list().execute.return_value = {"items": [video("v1")]}
        youtube.videos().list.reset_mock()
        with mock.patch.object(t, "build_youtube", return_value=youtube):
            t.get_channel_videos("UCabc", "2026-11-01T00:00:00Z", "2026-11-30T00:00:00Z")
        self.assertEqual(youtube.videos().list.call_args.kwargs["part"], "snippet,status")


class PlaylistLoggingTests(unittest.TestCase):
    def test_playlist_path_never_prints_a_title(self):
        youtube = mock.Mock()
        youtube.playlistItems().list().execute.return_value = {
            "items": [{"snippet": {"resourceId": {"videoId": "priv1"}}}]}
        secret = video("priv1", "Secret Roadmap Title", privacy="private")
        youtube.videos().list().execute.return_value = {"items": [secret]}
        with mock.patch.object(t, "build_youtube", return_value=youtube), \
                mock.patch.object(t.time, "sleep"), mock.patch("builtins.print") as printed:
            videos = t.get_playlist_videos("PLx")
        log = " ".join(str(c) for c in printed.call_args_list)
        self.assertEqual([v["id"] for v in videos], ["priv1"])
        self.assertIn("priv1", log)
        self.assertNotIn("Secret Roadmap Title", log)


class LongTitleTests(DirTestCase):
    def long_video(self):
        raw = "x" * 100
        first = raw + " " + " ".join(["wordy"] * 200)
        return video(title=raw, description=first + "\nmore")

    def test_completed_title_is_capped_at_a_word_boundary(self):
        title = t.video_title(self.long_video())
        self.assertLessEqual(len(title), t.MAX_COMPLETED_TITLE_CHARS)
        self.assertTrue(title.endswith("wordy"))
        self.assertTrue(title.startswith("x" * 100))

    def test_filename_stays_well_under_255_bytes(self):
        name = os.path.basename(t.file_for_video(self.args, self.long_video()))
        self.assertLess(len(name.encode()), 200)
        # Any long title, not just completed ones, gets a capped slug.
        huge = video(title="word " * 200)
        self.assertLess(len(os.path.basename(t.file_for_video(self.args, huge)).encode()), 200)

    def test_markdown_for_a_very_long_title_can_be_written(self):
        v = self.long_video()
        v["transcript"], v["timestamped"] = "x " * 100, "[00:00:00] x\n[00:05:00] y"
        with mock.patch.object(t, "openai_key", ""):
            t.write_markdown(self.args, v)
        self.assertTrue(os.path.isfile(t.file_for_video(self.args, v)))


class UrlLineInDescriptionTests(DirTestCase):
    def test_last_url_line_is_the_videos_own(self):
        with open(os.path.join(self.dir, "a.md"), "w") as f:
            f.write("# T\n\n## Description\n\nURL: https://www.youtube.com/watch?v=OTHERvideo1\n\n"
                    "URL: https://www.youtube.com/watch?v=REALvideo_01\n\n## Summary\n")
        self.assertEqual(t.existing_video_ids(self.dir), {"REALvideo_01"})

    def test_duplicate_check_uses_the_last_url_line_too(self):
        with open(os.path.join(self.dir, "new.md"), "w") as f:
            f.write("URL: https://www.youtube.com/watch?v=OTHERvideo1\n\nURL: https://www.youtube.com/watch?v=NEWvideo_001\n")
        write_transcript(self.dir, "old.md", "OTHERvideo1")
        self.assertEqual(check_duplicates.find_duplicates(self.dir, ["new.md"]), {})


class PlaceholderEdgeTests(unittest.TestCase):
    def test_ordinary_bracketed_text_is_not_a_placeholder(self):
        for text in ("[Add-on]", "[Insert coin]", "[Add to calendar]", "[ADD-ON]", "[Instructions]"):
            self.assertIsNone(t.find_placeholder(f"x {text} y"), text)

    def test_template_forms_still_match(self):
        for text in ("[Add Pyroscope/GCX docs and blog links]", "[INSTRUCTIONS: EDIT ANY AREA]",
                     "[INSERT TIMESTAMPS IF VIDEO IS 5 MIN OR MORE]", "[ADD LINKS]", "[add the docs and blog links]"):
            self.assertIsNotNone(t.find_placeholder(f"x {text} y"), text)


class DedupeRulesTests(unittest.TestCase):
    def test_markdown_rules_are_not_collapsed(self):
        desc = "Part one\n----------\nbody text here\n----------\nPart two\n==========\n==========\n"
        self.assertEqual(t.dedupe_description(desc), desc.rstrip("\n"))

    def test_repeated_text_lines_still_collapse(self):
        self.assertEqual(t.dedupe_description("same long line\nsame long line").count("same long line"), 1)


class BatchDuplicateLimitTests(DirTestCase):
    def test_in_batch_duplicates_do_not_count_toward_the_limit(self):
        a, a2, b, c = video("aaa"), video("aaa", "Renamed"), video("bbb"), video("ccc")
        args = argparse.Namespace(path=self.dir, playlist="PLx", channel="UCx", start="s", end="e",
                                  limit=2, days=None)
        with mock.patch.object(t.time, "sleep"), \
                mock.patch.object(t, "get_playlist_videos", return_value=[a, b]), \
                mock.patch.object(t, "get_channel_videos", return_value=[a2, c]), \
                mock.patch.object(t, "fetch_transcripts") as fetch:
            t.main(args)
        self.assertEqual([t.get_id(v) for v in fetch.call_args.args[1]], ["aaa", "bbb"])


class PlaceholderTests(DirTestCase):
    def test_detects_youtube_template_text(self):
        for text in ("[INSTRUCTIONS: EDIT ANY AREA IN BRACKETS]", "[INSERT DESCRIPTION HERE]",
                     "Links: [Add Pyroscope/GCX docs and blog links]"):
            self.assertIsNotNone(t.find_placeholder(f"Intro\n{text}\nThanks"), text)

    def test_ordinary_brackets_are_fine(self):
        self.assertIsNone(t.find_placeholder("See [the docs](https://grafana.com) and [Addendum] [1]"))
        self.assertIsNone(t.find_placeholder("Date: [TBD] and [TODO] later"))
        self.assertIsNone(t.find_placeholder(""))
        self.assertIsNone(t.find_placeholder(None))

    def test_placeholder_video_is_skipped_and_logged_once_by_main(self):
        draft = video("draft1", description="[INSERT DESCRIPTION HERE]")
        args = argparse.Namespace(path=self.dir, playlist=None, channel="chan", start=None,
                                  end=None, limit=None)
        with mock.patch.object(t, "get_channel_videos", return_value=[draft]), \
                mock.patch.object(t, "get_transcript") as get_transcript, \
                mock.patch.object(t.time, "sleep"), mock.patch.object(t.random, "uniform", return_value=0), \
                mock.patch("builtins.print") as printed:
            t.main(args)
        get_transcript.assert_not_called()
        logged = [c for c in printed.call_args_list
                  if "template placeholder" in str(c) and "draft1" in str(c)]
        self.assertEqual(len(logged), 1)


STAMPED = ("[00:00:00] a " + " ".join(f"\n[00:{m:02d}:00] w" for m in range(1, 10)))


class CleanupFallbackTests(unittest.TestCase):
    def run_cleanup(self, replies):
        client = mock.Mock()
        with mock.patch.object(t, "openai_key", "k"), \
                mock.patch.object(t.openai, "OpenAI", return_value=client), \
                mock.patch.object(t, "chat", side_effect=replies) as chat:
            return t.openai_cleanup(video(), "word " * 200, "vid"), chat

    def test_full_length_cleanup_is_kept(self):
        # summary, then one chunk
        (summary, cleaned), _ = self.run_cleanup(["Summary", "word " * 190])
        self.assertEqual(summary, "Summary")
        self.assertTrue(cleaned.startswith("word"))

    def test_truncated_after_retry_falls_back_to_raw(self):
        (summary, cleaned), chat = self.run_cleanup(["Summary", "In conclusion, short.", "Still short."])
        self.assertEqual(summary, "Summary")
        self.assertIsNone(cleaned)
        self.assertEqual(chat.call_count, 3)

    def test_retry_that_recovers_is_used(self):
        (_, cleaned), _ = self.run_cleanup(["Summary", "short", "word " * 190])
        self.assertTrue(cleaned.startswith("word"))


class ChapterTests(unittest.TestCase):
    DESC = "About\n00:00 Intro\n1:30 - Demo of alerts\n[12:05] Q&A with guests\nThanks!"

    def test_description_timestamps_are_reused(self):
        self.assertEqual(t.description_chapters(self.DESC),
                         "00:00:00 Intro\n00:01:30 Demo of alerts\n00:12:05 Q&A with guests")

    def test_hour_long_timestamps(self):
        d = "0:00 Start\n10:00 Middle\n1:02:03 End"
        self.assertEqual(t.description_chapters(d).splitlines()[-1], "01:02:03 End")

    def test_needs_three_chapters_starting_at_zero(self):
        self.assertIsNone(t.description_chapters("00:00 One\n01:00 Two"))
        self.assertIsNone(t.description_chapters("00:10 One\n01:00 Two\n02:00 Three"))
        self.assertIsNone(t.description_chapters("Posted at 12:30 today"))

    def test_create_chapters_prefers_description_and_skips_model(self):
        stamped = "[00:00:00] a\n[00:12:00] b\n[00:13:00] c"
        with mock.patch.object(t, "chat") as chat:
            out = t.create_chapters(video(description=self.DESC), stamped, "vid")
        self.assertIn("Demo of alerts", out)
        chat.assert_not_called()

    def test_short_videos_get_no_chapters(self):
        with mock.patch.object(t, "chat") as chat:
            self.assertIsNone(t.create_chapters(video(description=self.DESC), "[00:00:00] a\n[00:00:45] b", "v"))
        chat.assert_not_called()
        self.assertTrue(t.is_short_video("[00:00:00] a\n[00:00:45] b"))
        self.assertFalse(t.is_short_video("[00:00:00] a\n[00:10:00] b"))
        self.assertFalse(t.is_short_video("no markers"))

    def test_generic_titles_are_never_written(self):
        stamped = "\n".join(f"[00:{m:02d}:00] words" for m in range(0, 30, 3))

        def fake_chat(client, system, text, temperature):
            first = text.strip().split("]")[0].lstrip("[")
            return f"{first} Discussion" if first == "00:00:00" else f"{first} Setting up Alloy at {first}"
        with mock.patch.object(t, "openai_key", "k"), mock.patch.object(t.openai, "OpenAI"), \
                mock.patch.object(t, "chat", side_effect=fake_chat):
            out = t.create_chapters(video(), stamped, "vid")
        self.assertNotIn("Discussion", out)
        self.assertNotIn("00:00:00 Setting up Alloy", out)
        # YouTube needs the list to start at 00:00:00; the dropped first part gets a neutral Intro.
        self.assertTrue(out.startswith("00:00:00 Intro\n00:"))

    def test_generic_title_detection(self):
        self.assertTrue(t.is_generic_title("Discussion"))
        self.assertTrue(t.is_generic_title("Q&A"))
        self.assertFalse(t.is_generic_title("Discussion of Tempo sampling"))


class RepeatedChapterTitleTests(unittest.TestCase):
    STAMPED = "\n".join(f"[00:{m:02d}:00] words" for m in range(0, 30, 3))

    def run_chapters(self, fake_chat):
        with mock.patch.object(t, "openai_key", "k"), mock.patch.object(t.openai, "OpenAI"), \
                mock.patch.object(t, "chat", side_effect=fake_chat):
            return t.create_chapters(video(), self.STAMPED, "vid")

    def titles(self, out):
        return [line.split(" ", 1)[1] for line in out.splitlines()]

    def test_the_retry_names_the_rejected_title_and_the_model_answers_differently_only_when_told(self):
        prompts = []

        def fake_chat(client, system, text, temperature):
            prompts.append(system)
            first = text.strip().split("]")[0].lstrip("[")
            if first == "00:00:00":
                return f"{first} Introduction to Grafana Notebooks"
            if "You answered 'Introduction to Grafana Notebooks'" in system:
                return f"{first} Notebook cells in practice at {first}"
            return f"{first} Introduction to Grafana Notebooks"  # without being told, it repeats chapter one
        titles = self.titles(self.run_chapters(fake_chat))
        self.assertEqual(len(titles), len({title.lower() for title in titles}))
        self.assertEqual(titles[0], "Introduction to Grafana Notebooks")
        self.assertIn("Notebook cells in practice at 00:09:00", titles)
        retry = [p for p in prompts if "You answered" in p]
        self.assertTrue(retry)
        self.assertTrue(all("which is generic or repeats an earlier chapter" in p
                            and "do not repeat any): Introduction to Grafana Notebooks" in p for p in retry))
        self.assertFalse(any("You answered" in p for p in prompts[:2]))

    def test_repeats_are_dropped_and_too_few_chapters_left_means_no_chapters(self):
        """Every window repeats one title, so only one chapter survives. YouTube ignores a list of fewer than
        three chapters, so the generator reports no chapters instead of writing one."""
        def fake_chat(client, system, text, temperature):
            first = text.strip().split("]")[0].lstrip("[")
            return f"{first} Introduction to Grafana Notebooks"
        self.assertEqual(self.run_chapters(fake_chat), "Chapters not available")

    def test_two_chapters_left_after_dropping_repeats_is_still_no_chapters(self):
        def fake_chat(client, system, text, temperature):
            first = text.strip().split("]")[0].lstrip("[")
            return f"{first} " + ("Alerting rules" if first >= "00:15:00" else "Introduction to Notebooks")
        self.assertEqual(self.run_chapters(fake_chat), "Chapters not available")

    def test_titles_differing_only_in_case_or_punctuation_count_as_repeats(self):
        self.assertEqual(t.chapter_key("Intro to Notebooks!"), t.chapter_key("intro to  notebooks"))

    def test_different_non_latin_titles_are_all_kept(self):
        names = {"00:00:00": "Введение", "00:09:00": "Обзор алертов", "00:15:00": "入门指南", "00:21:00": "告警规则"}

        def fake_chat(client, system, text, temperature):
            first = text.strip().split("]")[0].lstrip("[")
            return f"{first} {names[first]}"
        titles = self.titles(self.run_chapters(fake_chat))
        self.assertEqual(titles, list(names.values()))
        self.assertNotEqual(t.chapter_key("Grafana 入门"), t.chapter_key("Grafana 告警"))
        self.assertEqual(t.chapter_key("Año"), t.chapter_key("año!"))

    def test_titles_that_differ_only_in_a_symbol_are_not_repeats(self):
        self.assertEqual(len({t.chapter_key(title) for title in ("C++", "C#", "C")}), 3)
        names = {"00:00:00": "Writing C", "00:09:00": "Writing C++", "00:15:00": "Writing C#"}

        def fake_chat(client, system, text, temperature):
            first = text.strip().split("]")[0].lstrip("[")
            return f"{first} {names.get(first, 'Writing C')}"
        self.assertEqual(self.titles(self.run_chapters(fake_chat))[:3], list(names.values()))

    def test_when_the_first_windows_chapter_is_dropped_the_list_starts_with_a_neutral_intro(self):
        """A later chapter must not be moved to 00:00:00: a reader who clicks it would land in unrelated
        opening talk. The surviving chapters keep their own start times."""
        def fake_chat(client, system, text, temperature):
            first = text.strip().split("]")[0].lstrip("[")
            if first == "00:00:00":
                return f"{first} Discussion"  # generic, so the first window gets no chapter
            return f"{first} Alerting rules at {first}"
        lines = self.run_chapters(fake_chat).splitlines()
        self.assertEqual(lines[0], "00:00:00 Intro")
        self.assertEqual(len(lines), 4)
        for line in lines[1:]:
            stamp, title = line.split(" ", 1)
            self.assertNotEqual(stamp, "00:00:00")
            self.assertEqual(title, f"Alerting rules at {stamp}")

    def test_a_later_window_that_answers_00_00_00_keeps_its_chapter_at_its_own_start(self):
        """valid_chapters allows 00:00:00 for every window; a chapter at that time from a later window would
        be removed behind the Intro, so it is placed at the start of its own window instead."""
        starts = [marker for marker, _ in t.split_windows(self.STAMPED, 4)]

        def fake_chat(client, system, text, temperature):
            first = text.strip().split("]")[0].lstrip("[")
            if first == starts[0]:
                return f"{first} Discussion"
            if first == starts[1]:
                return "00:00:00 Alerting rules"
            return f"{first} Notebook topic at {first}"
        lines = self.run_chapters(fake_chat).splitlines()
        self.assertEqual(lines[0], "00:00:00 Intro")
        self.assertEqual(lines[1], f"{starts[1]} Alerting rules")
        self.assertEqual(len(lines), 4)

    def test_the_first_windows_chapter_is_moved_to_the_start_of_the_video(self):
        def fake_chat(client, system, text, temperature):
            first = text.strip().split("]")[0].lstrip("[")
            if first == "00:00:00":
                return "00:03:00 Opening topic"
            return f"{first} Notebook topic at {first}"
        lines = self.run_chapters(fake_chat).splitlines()
        self.assertEqual(lines[0], "00:00:00 Opening topic")
        self.assertNotIn("Intro", "\n".join(lines))

    def test_the_intro_counts_towards_the_minimum_of_three_chapters(self):
        starts = [marker for marker, _ in t.split_windows(self.STAMPED, 4)]

        def fake_chat(client, system, text, temperature):
            first = text.strip().split("]")[0].lstrip("[")
            if first in (starts[0], starts[3]):
                return f"{first} Discussion"
            return f"{first} Notebook topic at {first}"
        lines = self.run_chapters(fake_chat).splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0], "00:00:00 Intro")

    def test_an_intro_and_only_one_other_chapter_is_still_no_chapters(self):
        def fake_chat(client, system, text, temperature):
            first = text.strip().split("]")[0].lstrip("[")
            if first < "00:20:00":
                return f"{first} Discussion"
            return f"{first} Alerting rules at {first}"
        self.assertEqual(self.run_chapters(fake_chat), "Chapters not available")

    def test_one_dropped_window_does_not_discard_every_chapter_of_a_short_video(self):
        stamped = "\n".join(f"[00:{m:02d}:00] words" for m in range(0, 12))

        def fake_chat(client, system, text, temperature):
            first = text.strip().split("]")[0].lstrip("[")
            return f"{first} Discussion" if "[00:05:00]" in text else f"{first} Notebook topic at {first}"
        with mock.patch.object(t, "openai_key", "k"), mock.patch.object(t.openai, "OpenAI"), \
                mock.patch.object(t, "chat", side_effect=fake_chat):
            out = t.create_chapters(video(), stamped, "vid")
        self.assertEqual(len(out.splitlines()), 3)
        self.assertTrue(out.startswith("00:00:00 "))

    def test_numbers_with_a_decimal_point_are_different_titles(self):
        self.assertNotEqual(t.chapter_key("What is new in Tempo 2.0"), t.chapter_key("What is new in Tempo 20"))
        self.assertEqual(t.chapter_key("Tempo 2.0."), t.chapter_key("tempo 2.0"))
        self.assertEqual(t.chapter_key("Wrap up."), t.chapter_key("wrap up"))


class EventTypeTests(unittest.TestCase):
    """The summary must take the event type from the title and description, not assume a community call.
    Nothing here proves what a live model writes; it checks what the model is given and how a reply is handled."""

    def calls(self, **video_kwargs):
        seen = []

        def fake_chat(client, system, user, temperature):
            seen.append((system, user))
            return "A customer talk about Grafana. " * 20
        v = video(**video_kwargs)
        stamped = "\n".join(f"[00:{m:02d}:00] words" for m in range(0, 30, 3))
        with mock.patch.object(t, "openai_key", "k"), mock.patch.object(t.openai, "OpenAI"), \
                mock.patch.object(t, "chat", side_effect=fake_chat), mock.patch("builtins.print"):
            result = t.openai_cleanup(v, "words " * 50, "vid")
            t.create_chapters(v, stamped, "vid")
        return seen, result

    def test_no_prompt_assumes_a_community_call(self):
        seen, _ = self.calls(title="How Bayer runs Grafana: a customer presentation",
                             description="Bayer talks about their setup.")
        for system, _ in seen:
            self.assertNotIn("community call", system.replace(t.EVENT_TYPE_RULES, ""))

    def test_summary_prompt_takes_event_type_from_title_and_description_and_gives_both(self):
        seen, _ = self.calls(title="Fireside chat with thredd", description="A chat about payments.")
        summary = seen[0][0]
        self.assertIn("title and description only", summary)
        self.assertIn("Video title: Fireside chat with thredd", summary)
        self.assertIn("Description: A chat about payments.", summary)

    def test_the_publish_date_is_not_given_to_the_model_so_it_cannot_be_called_the_event_date(self):
        v = video(title="Fireside chat with thredd", description="A chat about payments.")
        self.assertIn("2026-11-03", t.get_publish(v))
        self.assertNotIn("Published", t.video_context(v))
        seen, _ = self.calls(title="Fireside chat with thredd", description="A chat about payments.")
        self.assertTrue(seen)
        for system, user in seen:
            self.assertNotIn("2026-11-03", system + user)
            self.assertNotIn("Published:", system)

    def test_the_model_reply_is_returned_as_written_by_the_model(self):
        _, (summary, cleaned) = self.calls(title="Fireside chat with thredd", description="A chat.")
        self.assertTrue(summary.startswith("A customer talk about Grafana."))
        self.assertTrue(cleaned.startswith("A customer talk about Grafana."))


class TitleCleanTests(DirTestCase):
    RAW = "02   Grafana   ObservabilityCON 26   London"

    def test_clean_title_collapses_spaces(self):
        self.assertEqual(t.clean_title(f"  {self.RAW} "), "02 Grafana ObservabilityCON 26 London")

    def test_filename_uses_clean_title(self):
        name = os.path.basename(t.file_for_video(self.args, video(title=self.RAW)))
        self.assertEqual(name, "2026-11-03T18:58:57Z-02-grafana-observabilitycon-26-london.md")

    def test_markdown_heading_uses_clean_title(self):
        v = video(title=self.RAW)
        v["transcript"], v["timestamped"] = "x " * 100, "[00:00:00] " + "x " * 100 + "\n[00:05:00] y"
        with mock.patch.object(t, "openai_key", ""):
            t.write_markdown(self.args, v)
        with open(t.file_for_video(self.args, v)) as f:
            self.assertEqual(f.readline().strip(), "# 02 Grafana ObservabilityCON 26 London")


class DescriptionDedupeTests(DirTestCase):
    DESC = ("Intro text here\n\nThanks for watching!\n\n#Grafana #Pyroscope\n---\nThanks for watching! \n\n"
            "Like and subscribe\n\n#Grafana #Observability")

    def test_repeated_lines_are_dropped_once_seen(self):
        out = t.dedupe_description(self.DESC)
        self.assertEqual(out.count("Thanks for watching!"), 1)
        self.assertIn("#Grafana #Pyroscope", out)
        self.assertIn("#Grafana #Observability", out)
        self.assertNotIn("\n\n\n", out)

    def test_short_and_blank_lines_are_kept(self):
        self.assertEqual(t.dedupe_description("---\na\n---\n\n\nx\n---"), "---\na\n---\n\nx\n---")

    def test_written_description_has_one_footer(self):
        v = video(description=self.DESC)
        v["transcript"], v["timestamped"] = "x " * 100, "[00:00:00] x\n[00:05:00] y"
        with mock.patch.object(t, "openai_key", ""):
            t.write_markdown(self.args, v)
        with open(t.file_for_video(self.args, v)) as f:
            self.assertEqual(f.read().count("Thanks for watching!"), 1)


class TruncatedTitleTests(unittest.TestCase):
    FULL = "Grafana ObservabilityCON 26 London: Building an Observable Enterprise for AI Driven Operations"
    CUT = "01   Grafana ObservabilityCON 26   London   Building an Observable Enterprise for AI Driven Operatio"

    def test_title_at_limit_is_completed_from_the_description_first_line(self):
        raw = (self.FULL + " and more words to fill up")[:100]
        self.assertEqual(len(raw), 100)
        v = video(title=raw, description=f"\n{self.FULL} and more words to fill up and beyond\nMore")
        self.assertEqual(t.video_title(v), f"{self.FULL} and more words to fill up and beyond")

    def setUp(self):
        t._warned_truncated_titles.clear()

    def test_truncated_title_without_matching_description_is_marked_and_warns(self):
        self.assertEqual(len(self.CUT), 100)
        v = video(title=self.CUT, description="[INSERT DESCRIPTION]")
        with mock.patch("builtins.print") as printed:
            self.assertEqual(t.video_title(v), t.clean_title(self.CUT) + "\u2026")
        self.assertTrue(any("may be truncated" in str(c) for c in printed.call_args_list))

    def test_truncated_title_warns_once_per_video_however_often_it_is_read(self):
        v = video(title=self.CUT, description="[INSERT DESCRIPTION]")
        with mock.patch("builtins.print") as printed:
            titles = {t.video_title(v) for _ in range(5)}
            t.video_title(video(video_id="other_id_11", title=self.CUT, description=""))
        self.assertEqual(len(titles), 1)
        self.assertEqual(len([c for c in printed.call_args_list if "may be truncated" in str(c)]), 2)

    def test_marked_title_reaches_the_heading_and_the_marker_is_not_doubled(self):
        v = video(title=self.CUT, description="[INSERT DESCRIPTION]")
        v["transcript"], v["timestamped"] = "x " * 100, "[00:00:00] x\n[00:05:00] y"
        with mock.patch.object(t, "openai_key", ""), mock.patch("builtins.print"):
            args = argparse.Namespace(path=tempfile.mkdtemp())
            self.addCleanup(lambda: shutil.rmtree(args.path))
            t.write_markdown(args, v)
            with open(t.file_for_video(args, v)) as f:
                heading = f.readline().rstrip("\n")
        self.assertTrue(heading.endswith("Operatio\u2026"))
        self.assertFalse(heading.endswith("\u2026\u2026"))

    def test_a_title_that_already_ends_in_the_mark_is_not_given_a_second_one(self):
        raw = "z" * 99 + "\u2026"
        self.assertEqual(len(raw), 100)
        with mock.patch("builtins.print"):
            self.assertEqual(t.video_title(video(title=raw, description="")), raw)

    def test_a_title_cut_before_a_dot_inside_a_name_or_number_is_marked(self):
        """The dot of "Node.js", "12.1" or "grafana.com" is not the end of a sentence."""
        for start, rest in (("Node", ".js and OpenTelemetry"), ("12", ".1 and how to upgrade"),
                            ("grafana", ".com/signup and start free")):
            t._warned_truncated_titles.clear()
            cut = "Getting started with " + "x" * (100 - len("Getting started with ") - len(start) - 1) + " " + start
            self.assertEqual(len(cut), 100)
            v = video(title=cut, description=f"Intro line\n{cut}{rest}\nMore")
            with mock.patch("builtins.print") as printed:
                self.assertEqual(t.video_title(v), cut + "\u2026")
                t.video_title(v)
            self.assertEqual(len([c for c in printed.call_args_list if "may be truncated" in str(c)]), 1)

    def test_a_title_of_exactly_100_characters_that_clearly_ends_is_not_marked_as_cut(self):
        sentence = "Why every team should look at their alerts before the pager goes off at night, a talk."
        raw = sentence + " " + "x" * (100 - len(sentence) - 1)
        self.assertEqual(len(raw), 100)
        done = raw[:-1] + "."
        with mock.patch("builtins.print") as printed:
            self.assertEqual(t.video_title(video(title=done, description="[INSERT DESCRIPTION]")), done)
            # The description repeats the whole title, so it is not cut either.
            self.assertEqual(t.video_title(video(title=raw, description=f"Line one\n{raw}\nMore")), raw)
        printed.assert_not_called()

    def test_a_100_character_title_that_the_description_continues_in_the_middle_of_a_word_is_still_marked(self):
        raw = "y" * 99 + "z"
        v = video(title=raw, description="Intro\n" + raw + "zzz later\n")
        with mock.patch("builtins.print"):
            self.assertEqual(t.video_title(v), raw + "\u2026")

    def test_a_title_cut_at_a_space_is_marked_when_the_description_continues_it_on_a_later_line(self):
        cut = "How to monitor your " + "x" * 71 + " and your"
        self.assertEqual(len(cut), 100)
        v = video(title=cut, description=f"Intro line\n{cut} Kubernetes clusters\nMore")
        with mock.patch("builtins.print") as printed:
            self.assertEqual(t.video_title(v), cut + "\u2026")
        self.assertTrue(any("may be truncated" in str(c) for c in printed.call_args_list))
        # The same text followed by sentence-ending punctuation or the end of the line is complete.
        for ending in ("", ".", "  "):
            t._warned_truncated_titles.clear()
            v = video(title=cut, description=f"Intro line\n{cut}{ending}\nMore")
            with mock.patch("builtins.print") as printed:
                self.assertEqual(t.video_title(v), cut)
            printed.assert_not_called()

    def test_the_limit_counts_a_title_after_html_entities_are_unescaped(self):
        """The API returns "&amp;" for "&", which is 5 characters in the stored text but 1 in the title."""
        unescaped = "Q" * 95 + " & ab"
        self.assertEqual(len(unescaped), 100)
        raw = unescaped.replace("&", "&amp;")
        self.assertGreater(len(raw), 100)
        with mock.patch("builtins.print"):
            self.assertTrue(t.video_title(video(title=raw, description="")).endswith("\u2026"))
        short = ("Q" * 40 + " &amp; ab")
        self.assertLess(len(short), 100)
        with mock.patch("builtins.print") as printed:
            self.assertFalse(t.video_title(video(title=short, description="")).endswith("\u2026"))
        printed.assert_not_called()

    def test_a_description_with_windows_line_endings_still_confirms_a_finished_title(self):
        title = "How to monitor your " + "x" * 71 + " and your"
        self.assertEqual(len(title), 100)
        v = video(title=title, description=f"Intro line\r\n{title}\r\nMore\r\n")
        with mock.patch("builtins.print") as printed:
            self.assertEqual(t.video_title(v), title)
        printed.assert_not_called()

    def test_titles_longer_than_the_limit_are_left_alone(self):
        self.assertEqual(t.video_title(video(title="w" * 120, description="")), "w" * 120)

    def test_short_titles_are_untouched_and_silent(self):
        with mock.patch("builtins.print") as printed:
            self.assertEqual(t.video_title(video(title="Short   title")), "Short title")
        printed.assert_not_called()


class ShortVideoOutputTests(DirTestCase):
    def test_short_video_has_no_chapters_or_cleaned_copy(self):
        v = video(title="eBPF in 1 minute")
        v["transcript"], v["timestamped"] = "so what is ebpf " * 10, "[00:00:00] so what is ebpf"
        with mock.patch.object(t, "openai_cleanup", return_value=["Sum", "cleaned copy"]):
            t.write_markdown(self.args, v)
        with open(t.file_for_video(self.args, v)) as f:
            text = f.read()
        self.assertNotIn("## Chapters", text)
        self.assertNotIn("cleaned copy", text)
        self.assertIn("## Raw YouTube Transcript", text)


class CheckDuplicatesTests(DirTestCase):
    def test_no_duplicates(self):
        write_transcript(self.dir, "a.md", "AAA")
        write_transcript(self.dir, "b.md", "BBB")
        self.assertEqual(check_duplicates.find_duplicates(self.dir), {})

    def test_new_file_duplicating_existing_one_fails(self):
        write_transcript(self.dir, "2026-11-04-logs-overview.md", "2EG695XU2nE")
        write_transcript(self.dir, "2026-11-10-logs-overview.md", "2EG695XU2nE")
        dupes = check_duplicates.find_duplicates(self.dir, ["2026-11-10-logs-overview.md"])
        self.assertEqual(dupes, {"2EG695XU2nE": ["2026-11-04-logs-overview.md", "2026-11-10-logs-overview.md"]})

    def test_old_duplicates_not_involving_new_files_are_ignored(self):
        write_transcript(self.dir, "old1.md", "OLD")
        write_transcript(self.dir, "old2.md", "OLD")
        write_transcript(self.dir, "new.md", "NEW")
        self.assertEqual(check_duplicates.find_duplicates(self.dir, ["new.md"]), {})

    def git(self, *cmd):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *cmd],
                       cwd=self.dir, check=True, capture_output=True)

    def test_cli_against_git_base(self):
        self.git("init", "-q", "-b", "main")
        write_transcript(self.dir, "old.md", "VID1")
        self.git("add", "."), self.git("commit", "-qm", "base")
        self.git("checkout", "-qb", "feature")
        write_transcript(self.dir, "new.md", "VID1")
        self.git("add", "."), self.git("commit", "-qm", "dup")
        with mock.patch("builtins.print"):
            self.assertEqual(check_duplicates.main(["--base", "main", "--path", self.dir]), 1)
            os.remove(os.path.join(self.dir, "new.md"))
            write_transcript(self.dir, "fresh.md", "VID2")  # untracked and unique
            self.git("commit", "-qam", "drop dup")
            self.assertEqual(check_duplicates.main(["--base", "main", "--path", self.dir]), 0)


class AnchoredUrlLineTests(DirTestCase):
    def write(self, name, text):
        with open(os.path.join(self.dir, name), "w") as f:
            f.write(text)

    def test_url_line_in_the_summary_or_transcript_is_not_the_videos(self):
        self.write("a.md", "# T\n\n## Description\n\nhi\n\nURL: https://www.youtube.com/watch?v=REALvideo_01\n\n"
                   "## Summary\n\nsum\n\nURL: https://www.youtube.com/watch?v=SPOKENvideo1\n\n"
                   "## Raw YouTube Transcript\n\nURL: https://www.youtube.com/watch?v=LATERvideo_1\n")
        self.assertEqual(t.existing_video_ids(self.dir), {"REALvideo_01"})
        self.assertEqual(check_duplicates.video_ids(os.path.join(self.dir, "a.md")), {"REALvideo_01"})

    def test_generated_file_round_trips(self):
        v = video("ROUNDtrip_01", description="URL: https://www.youtube.com/watch?v=OTHERvideo1")
        v["transcript"], v["timestamped"] = "word " * 80, "[00:30:00] word"
        with mock.patch.object(t, "openai_key", ""):
            t.write_markdown(self.args, v)
        self.assertEqual(t.existing_video_ids(self.dir), {"ROUNDtrip_01"})


class AtomicWriteTests(DirTestCase):
    def test_a_crash_while_writing_leaves_no_transcript_behind(self):
        v = video("CRASHvideo_1")
        v["transcript"], v["timestamped"] = "word " * 80, "[00:30:00] word"
        with mock.patch.object(t, "openai_key", ""), \
                mock.patch.object(t.os, "replace", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                t.write_markdown(self.args, v)
        self.assertEqual([n for n in os.listdir(self.dir) if n.endswith(".md")], [])
        self.assertEqual(t.existing_video_ids(self.dir), set())

    def test_a_finished_write_leaves_only_the_transcript(self):
        v = video("DONEvideo_001")
        v["transcript"], v["timestamped"] = "word " * 80, "[00:30:00] word"
        with mock.patch.object(t, "openai_key", ""):
            t.write_markdown(self.args, v)
        self.assertEqual(len(os.listdir(self.dir)), 1)


class RedactedLoggingTests(DirTestCase):
    def test_nothing_with_a_title_or_description_is_printed_for_a_bad_video(self):
        secret = "Secret launch title"
        bad = {"id": "", "snippet": {"title": secret, "description": "Secret description"}}
        with mock.patch("builtins.print") as printed:
            t.fetch_transcripts(self.args, [bad])
            t.write_markdown(self.args, bad)
            no_transcript = video("NOTRANSCRIPT1", title=secret)
            no_transcript["transcript"] = ""
            t.write_markdown(self.args, no_transcript)
        output = " ".join(str(a) for call in printed.call_args_list for a in call.args)
        self.assertNotIn("Secret", output)
        self.assertTrue(printed.called)


class ShortVideoCostTests(DirTestCase):
    def test_short_video_asks_openai_for_a_summary_only(self):
        v = video(title="eBPF in 1 minute")
        v["transcript"], v["timestamped"] = "so what is ebpf " * 10, "[00:00:00] so what is ebpf"
        with mock.patch.object(t, "openai_cleanup", return_value=["Sum", None]) as cleanup:
            t.write_markdown(self.args, v)
        self.assertIs(cleanup.call_args.kwargs["clean"], False)

    def test_long_video_still_gets_the_cleanup(self):
        v = video()
        v["transcript"], v["timestamped"] = "word " * 80, "[00:30:00] word"
        with mock.patch.object(t, "openai_cleanup", return_value=["Sum", "clean"]) as cleanup:
            t.write_markdown(self.args, v)
        self.assertIs(cleanup.call_args.kwargs["clean"], True)

    def test_summary_only_makes_one_model_call(self):
        with mock.patch.object(t, "openai_key", "k"), mock.patch.object(t.openai, "OpenAI"), \
                mock.patch.object(t, "chat", return_value="Summary") as chat:
            self.assertEqual(t.openai_cleanup(video(), "word " * 50, "vid", clean=False), ["Summary", None])
        self.assertEqual(chat.call_count, 1)


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *args):
        return json.dumps(self.payload).encode()


class AuditPublicTests(DirTestCase):
    def api(self, statuses):
        def urlopen(request, timeout=None):
            self.requested = request
            ids = urllib.parse.parse_qs(urllib.parse.urlparse(request.full_url).query)["id"][0].split(",")
            return FakeResponse({"items": [{"id": i, "status": {"privacyStatus": statuses[i]}}
                                           for i in ids if i in statuses]})
        return urlopen

    def run_main(self, statuses, *extra):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"YOUTUBE_API_KEY": "key-123"}), contextlib.redirect_stdout(out):
            code = audit_public.main(["--path", self.dir, *extra], urlopen=self.api(statuses))
        return code, out.getvalue()

    def test_all_public_passes(self):
        write_transcript(self.dir, "a.md", "AAA")
        code, out = self.run_main({"AAA": "public"})
        self.assertEqual(code, 0)
        self.assertIn("all 1", out)

    def test_unrecognized_source_files_fail_with_counts_only(self):
        write_transcript(self.dir, "public.md", "PUB")
        for name, content in (
                ("short-secret-title.md", "URL: https://youtu.be/SECRETID"),
                ("source-secret-title.md", "Source: https://www.youtube.com/watch?v=SECRETID"),
                ("missing-secret-title.md", "# Secret title\nNo source URL")):
            with open(os.path.join(self.dir, name), "w") as file:
                file.write(content)
        code, out = self.run_main({"PUB": "public"})
        self.assertEqual(code, 1)
        self.assertIn("UNVERIFIED: 3 transcript file(s)", out)
        for leaked in ("OK:", "secret-title", "Secret title", "SECRETID"):
            self.assertNotIn(leaked, out)
        code, details = self.run_main({"PUB": "public"}, "--details")
        self.assertEqual(code, 1)
        self.assertIn("missing-secret-title.md", details)

    def test_readme_and_generated_indexes_are_not_transcripts(self):
        write_transcript(self.dir, "public.md", "PUB")
        for name in ("README.md", "recurring-shows.md", "community-calls.md"):
            with open(os.path.join(self.dir, name), "w") as file:
                file.write("# Documentation or index\n")
        self.assertEqual(self.run_main({"PUB": "public"})[0], 0)

    def test_unreadable_files_fail_without_leaking_names_or_errors(self):
        write_transcript(self.dir, "secret-title.md", "SECRETID")
        for error in (PermissionError("secret-title.md"),
                      UnicodeDecodeError("utf-8", b"\xff", 0, 1, "secret-title")):
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(audit_public, "video_ids", side_effect=error):
                code, out = self.run_main({})
                self.assertEqual(code, 1)
                self.assertIn("UNVERIFIED: 1 transcript file(s)", out)
                self.assertNotIn("secret-title", out)
                self.assertNotIn("SECRETID", out)

    def test_unlisted_private_and_missing_videos_fail_with_counts_only(self):
        for name, vid in [("pub.md", "PUB"), ("unl-secret-title.md", "UNL"), ("priv-secret-title.md", "PRIV"),
                          ("gone-secret-title.md", "GONE")]:
            write_transcript(self.dir, name, vid)
        code, out = self.run_main({"PUB": "public", "UNL": "unlisted", "PRIV": "private"})  # GONE: not returned
        self.assertEqual(code, 1)
        self.assertIn("3 of 4", out)
        for leaked in ("UNL", "PRIV", "GONE", "secret-title"):
            self.assertNotIn(leaked, out)

    def test_details_flag_lists_files_for_private_use(self):
        write_transcript(self.dir, "unl.md", "UNL")
        code, out = self.run_main({"UNL": "unlisted"}, "--details")
        self.assertEqual(code, 1)
        self.assertIn("unl.md", out)

    def test_ids_are_sent_in_batches_and_the_key_stays_out_of_the_url(self):
        for i in range(120):
            write_transcript(self.dir, f"{i:03}.md", f"V{i:03}")
        calls = []
        def urlopen(request, timeout=None):
            calls.append(request)
            return FakeResponse({"items": []})
        audit_public.find_not_public(self.dir, "key-123", urlopen)
        self.assertEqual(len(calls), 3)
        self.assertNotIn("key-123", calls[0].full_url)
        self.assertEqual(calls[0].get_header("X-goog-api-key"), "key-123")

    def test_api_errors_cannot_leak_the_key_or_pass_silently(self):
        write_transcript(self.dir, "a.md", "AAA")
        def urlopen(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, 403, "quota", {}, None)
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"YOUTUBE_API_KEY": "key-123"}), contextlib.redirect_stdout(out):
            code = audit_public.main(["--path", self.dir], urlopen=urlopen)
        self.assertEqual(code, 2)
        self.assertIn("403", out.getvalue())
        self.assertNotIn("key-123", out.getvalue())

    def test_missing_key_is_a_cannot_audit_not_a_pass(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), contextlib.redirect_stdout(out):
            self.assertEqual(audit_public.main(["--path", self.dir]), 2)

    def test_connection_reset_while_reading_is_a_private_cannot_audit_error(self):
        write_transcript(self.dir, "secret-title.md", "SECRETID")
        with mock.patch.object(FakeResponse, "read", side_effect=ConnectionResetError(
                "key-123 SECRETID secret-title.md")):
            code, out = self.run_main({"SECRETID": "public"})
        self.assertEqual(code, 2)
        self.assertIn("ConnectionResetError", out)
        for leaked in ("key-123", "SECRETID", "secret-title"):
            self.assertNotIn(leaked, out)


# The raw captions of the Tempo community call around the lines the cleanup mislabelled: no speaker labels.
TEMPO_RAW = ("I'm going to make Marty talk about the first feature um oh yeah absolutely there's a dedicated UI "
             "already in progress yeah Zack do you want to add a link to the agenda DOC for that so that does "
             "that cover it just covers the data source and then I can drop a link to the documentation into "
             "this agenda cool thanks man")
TEMPO_CLEANED = ("# Grafana Tempo Community Call - February 8, 2024\n\n"
                 "### Experimental TraceQL Metrics\n\n"
                 "I'm going to make **Marty** talk about the first feature.\n\n"
                 "**Marty:** \"Oh yeah, absolutely! There's a dedicated UI already in progress.\"\n\n"
                 "**Zack:** \"Do you want to add a link to the agenda doc for that?\"\n\n"
                 "- **Marty**: It just covers the data source, and I can drop a link to the documentation.\n\n"
                 "Host: \"Cool, thanks!\"\n\n"
                 "## Cool thanks man\n\n"
                 "Note: this is a sentence with a colon.")


class InventedSpeakerLabelTests(unittest.TestCase):
    def test_labels_and_headings_not_in_the_captions_are_removed(self):
        out = t.remove_invented_structure(TEMPO_CLEANED, TEMPO_RAW)
        self.assertNotIn("**Zack:**", out)
        self.assertNotIn("**Marty:**", out)
        self.assertNotIn("**Marty**:", out)
        self.assertNotIn("Host:", out)
        self.assertNotRegex(out, r"(?m)^#")
        # The words stay, unattributed and unquoted; a heading made up by the cleanup is dropped, while
        # one whose words were spoken stays as plain text.
        # The captions say "Zack do you want to add a link": the host addressing Zack, so the name stays
        # where it was said instead of becoming a label.
        self.assertIn("\n\nZack, do you want to add a link to the agenda doc for that?\n\n", out)
        self.assertIn("\n\nOh yeah, absolutely! There's a dedicated UI already in progress.\n\n", out)
        self.assertIn("- It just covers the data source", out)
        self.assertNotIn("Experimental TraceQL Metrics", out)
        self.assertIn("\n\nCool thanks man\n\n", out)
        self.assertIn("make **Marty** talk", out)
        self.assertIn("Note: this is a sentence with a colon.", out)

    def test_a_sentence_with_a_colon_before_a_quote_is_not_a_label(self):
        text = 'He said: "we ship on Friday."\n\nthen: "lowercase is not a name"'
        self.assertEqual(t.remove_invented_structure(text, "he said we ship on friday then"), text)

    def test_a_spoken_name_keeps_i_and_product_names_capitalised(self):
        source = "Marty I think so Zack TraceQL is fast"
        out = t.remove_invented_structure("**Marty:** I think so.\n\n**Zack:** TraceQL is fast.", source)
        self.assertEqual(out, "Marty, I think so.\n\nZack, TraceQL is fast.")

    def test_labels_that_the_captions_have_are_kept(self):
        raw = "MARTY: so we demoed these >> ZACK: do you want to add a link"
        out = t.remove_invented_structure('**Marty:** So we demoed these.\n\n**Zack:** "Do you want a link?"', raw)
        self.assertIn("**Marty:** So we demoed these.", out)
        self.assertIn('**Zack:** "Do you want a link?"', out)

    def test_cleanup_applies_the_guard_and_the_prompt_forbids_labels(self):
        client = mock.Mock()
        reply = TEMPO_CLEANED + " filler" * 60
        with mock.patch.object(t, "openai_key", "k"), \
                mock.patch.object(t.openai, "OpenAI", return_value=client), \
                mock.patch.object(t, "chat", side_effect=["Summary", reply]) as chat:
            summary, cleaned = t.openai_cleanup(video(), TEMPO_RAW + " filler" * 60, "vid")
        self.assertNotIn("**Zack:**", cleaned)
        self.assertNotRegex(cleaned, r"(?m)^#")
        cleanup_prompt = chat.call_args_list[1].args[1]
        self.assertIn("Do not add speaker labels", cleanup_prompt)
        self.assertIn("do not add\n    headings", cleanup_prompt)


LINK_DESCRIPTION = """In this episode Marcelo talks about synthetic monitoring.

Contacto Marcelo:
LinkedIn: https://www.linkedin.com/in/someone/
GitHub: https://github.com/someone

Contact Nicole:
Mastodon: https://pkm.social/@someone
Site: https://someone-personal-site.example
Grafana profile: https://grafana.com/author/someone/

RESOURCES:
Loki docs: https://grafana.com/docs/loki/latest/
Demo repo: https://github.com/someone/demo-repo
Follow Ed on X: https://x.com/someone
Ask us on https://twitter.com/grafana or https://bsky.app/profile/someone.bsky.social anytime!

Learn more about Grafana Labs:
Website: https://grafana.com
Repo: https://github.com/grafana/grafana
LinkedIn: https://www.linkedin.com/company/grafana-labs/"""


class PersonalLinkTests(DirTestCase):
    def test_personal_links_are_removed_and_grafana_links_kept(self):
        out = t.strip_personal_links(LINK_DESCRIPTION)
        for personal in ("linkedin.com/in/", "github.com/someone\n", "pkm.social", "someone-personal-site",
                         "x.com/someone", "bsky.app", "Contacto Marcelo", "Follow Ed on X"):
            self.assertNotIn(personal, out + "\n")
        for kept in ("synthetic monitoring", "https://grafana.com/docs/loki/latest/",
                     "https://github.com/someone/demo-repo", "https://twitter.com/grafana",
                     "https://grafana.com/author/someone/", "Contact Nicole:", "anytime!",
                     "Website: https://grafana.com", "https://github.com/grafana/grafana",
                     "https://www.linkedin.com/company/grafana-labs/"):
            self.assertIn(kept, out)

    def test_written_transcript_and_model_context_have_no_personal_links(self):
        v = video(description=LINK_DESCRIPTION)
        v["transcript"] = "words " * 40
        v["timestamped"] = "[00:00:00] words"
        args = argparse.Namespace(path=self.dir)
        with mock.patch.object(t, "openai_cleanup", return_value=["Summary", None]), \
                mock.patch.object(t, "create_chapters", return_value=None):
            t.write_markdown(args, v)
        [name] = os.listdir(self.dir)
        with open(os.path.join(self.dir, name)) as f:
            written = f.read()
        self.assertNotIn("linkedin.com/in/", written)
        self.assertNotIn("someone-personal-site", written)
        self.assertIn("https://grafana.com/docs/loki/latest/", written)
        self.assertNotIn("linkedin.com/in/", t.video_context(v))


class RegenerateInPlaceWriteTests(DirTestCase):
    def test_a_failed_write_leaves_the_existing_file_untouched(self):
        write_transcript(self.dir, "2023-01-01T00:00:00Z-a.md", "aaa", "OLD A")
        path = os.path.join(self.dir, "2023-01-01T00:00:00Z-a.md")
        v = video("aaa")
        v["transcript"] = "new " * 40
        args = argparse.Namespace(path=self.dir)
        with mock.patch.object(t, "openai_cleanup", return_value=["Summary", None]), \
                mock.patch.object(t, "create_chapters", return_value=None), \
                mock.patch.object(t.os, "fsync", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                t.write_markdown(args, v, filename=path, regenerating=True)
        with open(path) as f:
            self.assertIn("OLD A", f.read())
        self.assertEqual(os.listdir(self.dir), ["2023-01-01T00:00:00Z-a.md"])
        with mock.patch.object(t, "openai_cleanup", return_value=["Summary", None]), \
                mock.patch.object(t, "create_chapters", return_value=None), \
                mock.patch.object(t.os, "replace", wraps=os.replace) as replace:
            t.write_markdown(args, v, filename=path, regenerating=True)
        replace.assert_called_once_with(f"{path}.tmp", path)
        self.assertEqual([n for n in os.listdir(self.dir) if n.endswith(".md")], ["2023-01-01T00:00:00Z-a.md"])

    def test_the_file_is_written_as_utf8_whatever_the_locale(self):
        v = video("aaa", title="Café con Grafana: sintéticos")
        v["transcript"] = "hola " * 40
        args = argparse.Namespace(path=self.dir)
        real_open = open
        def latin1_default(file, mode="r", *a, **k):
            k.setdefault("encoding", "latin-1") if "b" not in mode else None
            return real_open(file, mode, *a, **k)
        with mock.patch.object(t, "openai_cleanup", return_value=["Resumen \u2014 sintéticos", None]), \
                mock.patch.object(t, "create_chapters", return_value=None), \
                mock.patch("builtins.open", side_effect=latin1_default):
            t.write_markdown(args, v)
        [name] = os.listdir(self.dir)
        with open(os.path.join(self.dir, name), encoding="utf-8") as f:
            self.assertIn("Resumen \u2014 sintéticos", f.read())



def openai_error(cls, status, body=None):
    import httpx
    response = httpx.Response(status, request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions"))
    return cls("upstream error text", response=response, body=body)


class OpenAISetupErrorTests(DirTestCase):
    def setUp(self):
        super().setUp()
        for name, vid in (("2023-01-01T00:00:00Z-a.md", "aaa"), ("2023-02-01T00:00:00Z-b.md", "bbb"),
                          ("2023-03-01T00:00:00Z-c.md", "ccc")):
            write_transcript(self.dir, name, vid, "OLD")
        self.args = argparse.Namespace(path=self.dir, video_ids=None, limit=3, offset=0, regenerate=True)
        self.selected = list(t.existing_files_by_id(self.dir).items())

    def run_batch(self, error):
        with mock.patch.object(t.time, "sleep"), \
                mock.patch.object(t, "get_transcript", return_value=("new " * 40, "[00:00:00] new")) as fetch, \
                mock.patch.object(t, "openai_cleanup", side_effect=error), \
                mock.patch.object(t, "create_chapters", return_value=None):
            try:
                return t.regenerate_transcripts(self.args, self.selected, [video(v) for v, _ in self.selected]), fetch
            except t.OpenAISetupError as e:
                return e, fetch

    def test_a_rejected_key_stops_the_batch_before_more_captions_are_fetched(self):
        import openai
        for error in (openai_error(openai.AuthenticationError, 401),
                      openai_error(openai.PermissionDeniedError, 403),
                      openai_error(openai.NotFoundError, 404),
                      openai_error(openai.RateLimitError, 429, {"code": "insufficient_quota"})):
            result, fetch = self.run_batch(error)
            self.assertIsInstance(result, t.OpenAISetupError, type(error).__name__)
            self.assertEqual(fetch.call_count, 1, type(error).__name__)
            # Only the error type is reported, never the response text.
            self.assertNotIn("upstream error text", str(result))

    def test_a_passing_rate_limit_is_one_video_failure(self):
        import openai
        result, fetch = self.run_batch(openai_error(openai.RateLimitError, 429, {"code": "rate_limit_exceeded"}))
        self.assertEqual(result, [])
        self.assertEqual(fetch.call_count, 3)

    def main_regenerate(self, cleanup):
        summary = os.path.join(self.dir, "summary.md")
        with mock.patch.object(t.time, "sleep"), mock.patch.object(t, "openai_key", "k"), \
                mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": summary}), \
                mock.patch.object(t, "fetch_video_details", side_effect=lambda ids: [video(i) for i in ids]), \
                mock.patch.object(t, "get_transcript", return_value=("new " * 40, "[00:00:00] new")), \
                mock.patch.object(t, "openai_cleanup", side_effect=cleanup), \
                mock.patch.object(t, "create_chapters", return_value=None):
            code = t.main(self.args)
        with open(summary) as f:
            return code, f.read()

    def test_a_batch_with_failed_videos_exits_3_and_lists_them_in_the_job_summary(self):
        def cleanup(v, *a, **k):
            if v["id"] == "bbb":
                raise RuntimeError("one bad response")
            return ["NEW SUMMARY", None]
        code, summary = self.main_regenerate(cleanup)
        self.assertEqual(code, 3)
        self.assertIn("2 of 3 transcripts regenerated", summary)
        self.assertIn("`bbb`", summary)
        self.assertNotIn("one bad response", summary)

    def test_a_clean_batch_exits_0(self):
        code, summary = self.main_regenerate(lambda *a, **k: ["NEW SUMMARY", None])
        self.assertEqual(code, 0)
        self.assertIn("3 of 3 transcripts regenerated", summary)
        self.assertNotIn("Not regenerated", summary)

    def test_the_command_line_exits_with_the_batch_status(self):
        # sys.exit() turns a string into status 1 with the message on stderr.
        import openai
        def partial(v, *a, **k):
            raise RuntimeError("bad")
        def rejected(v, *a, **k):
            raise openai_error(openai.AuthenticationError, 401)
        argv = ["--regenerate", "--limit", "1", "--path", self.dir]
        for cleanup, expected in ((partial, 3), (rejected, "ERROR: OpenAI refused")):
            with mock.patch.object(t.time, "sleep"), mock.patch.object(t, "openai_key", "k"), \
                    mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}), \
                    mock.patch.object(t, "fetch_video_details", side_effect=lambda ids: [video(i) for i in ids]), \
                    mock.patch.object(t, "get_transcript", return_value=("new " * 40, "[00:00:00] new")), \
                    mock.patch.object(t, "openai_cleanup", side_effect=cleanup), \
                    mock.patch.object(t, "create_chapters", return_value=None):
                status = t.run_cli(argv)
            if isinstance(expected, int):
                self.assertEqual(status, expected)
            else:
                self.assertTrue(status.startswith(expected), status)



class WorkflowFetchStepTests(unittest.TestCase):
    """transcripts/workflow_fetch.sh, the workflow's "Fetch transcripts" step, run with a stand-in python."""
    SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "workflow_fetch.sh")

    def run_step(self, exit_status=0, **inputs):
        work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, work)
        calls, output = os.path.join(work, "calls"), os.path.join(work, "output")
        fake = os.path.join(work, "python")
        with open(fake, "w") as f:
            f.write(f'#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done > "{calls}"\nexit {exit_status}\n')
        os.chmod(fake, 0o755)
        env = {"PATH": os.environ["PATH"], "PYTHON": fake, "GITHUB_OUTPUT": output, **inputs}
        done = subprocess.run(["bash", self.SCRIPT], env=env, capture_output=True, text=True, cwd=work)
        read = lambda path: open(path).read().split("\n")[:-1] if os.path.exists(path) else None
        return done.returncode, read(calls), read(output)

    def test_weekly_run_passes_days(self):
        self.assertEqual(self.run_step(DAYS="14"), (0, ["transcripts.py", "--days", "14"], None))

    def test_regeneration_passes_every_given_input_so_the_cli_can_reject_bad_combinations(self):
        status, calls, _ = self.run_step(REGENERATE="true", VIDEO_IDS="-bxMP9lbHG4,abc", LIMIT="5", OFFSET="10")
        self.assertEqual(calls, ["transcripts.py", "--regenerate", "--video-ids=-bxMP9lbHG4,abc", "--limit", "5",
                                 "--offset", "10"])
        _, calls, _ = self.run_step(REGENERATE="true", LIMIT="28", OFFSET="0")
        self.assertEqual(calls, ["transcripts.py", "--regenerate", "--limit", "28"])

    def test_partial_failure_lets_the_pr_open_and_flags_the_job(self):
        status, _, output = self.run_step(exit_status=3, REGENERATE="true", LIMIT="2")
        self.assertEqual((status, output), (0, ["partial=true"]))

    def test_other_failures_fail_the_step(self):
        for code in (1, 2):
            status, _, output = self.run_step(exit_status=code, REGENERATE="true", LIMIT="2")
            self.assertEqual((status, output), (code, None))
        self.assertEqual(self.run_step(exit_status=1, DAYS="14")[0], 1)

    def test_regeneration_inputs_without_regenerate_are_refused(self):
        for inputs in ({"VIDEO_IDS": "abc"}, {"LIMIT": "3"}, {"OFFSET": "5"}):
            status, calls, _ = self.run_step(DAYS="14", **inputs)
            self.assertEqual((status, calls), (2, None), inputs)


class ReviewNitTests(DirTestCase):
    def test_video_ids_with_no_ids_in_it_is_an_error(self):
        args = argparse.Namespace(path=self.dir, video_ids=" , ", limit=None, offset=0)
        with self.assertRaises(SystemExit):
            t.select_regeneration(args, {})

    def test_project_accounts_are_kept_and_lookalike_domains_are_not_official(self):
        for url in ("https://github.com/open-telemetry", "https://x.com/opentelemetry",
                    "https://github.com/prometheus", "https://bsky.app/profile/cncf.bsky.social"):
            self.assertFalse(t.is_personal_link(url), url)
        self.assertIn("https://github.com/open-telemetry",
                      t.strip_personal_links("OpenTelemetry on GitHub: https://github.com/open-telemetry"))
        self.assertTrue(t.is_personal_link("https://github.com/someone"))
        for url in ("https://grafana.net/x", "https://play.grafana.net/x", "https://k6.io", "https://grafana.com/x"):
            self.assertTrue(t.is_official_link(url), url)
        for url in ("https://notgrafana.net/x", "https://notk6.io", "https://grafana.com.evil.example/x"):
            self.assertFalse(t.is_official_link(url), url)

    def test_unquoted_name_labels_in_a_dialogue_are_removed(self):
        cleaned = "Marty: Hey, yeah! We demoed these.\n\nSJ: B90 was pretty much half.\n\nNote: this stays."
        out = t.remove_invented_structure(cleaned, "hey yeah we demoed these b90 was pretty much half note this stays")
        self.assertNotIn("Marty:", out)
        self.assertNotIn("SJ:", out)
        self.assertIn("Hey, yeah! We demoed these.", out)
        # A single "Word:" line is ordinary text, not a dialogue.
        self.assertEqual(t.remove_invented_structure("Note: this stays.", "note this stays"), "Note: this stays.")

    def regenerate_one(self, existing, video_obj, cleaned=None):
        path = os.path.join(self.dir, "2023-01-01T00:00:00Z-a.md")
        with open(path, "w") as f:
            f.write(existing)
        args = argparse.Namespace(path=self.dir)
        with mock.patch.object(t.time, "sleep"), \
                mock.patch.object(t, "is_short_video", return_value=False), \
                mock.patch.object(t, "get_transcript", return_value=("word " * 120, "[00:00:00] " + "word " * 120)), \
                mock.patch.object(t, "openai_cleanup", return_value=["New summary", cleaned]), \
                mock.patch.object(t, "create_chapters", return_value=None):
            done = t.regenerate_transcripts(args, [("aaa", path)], [video_obj])
        with open(path) as f:
            return done, f.read()

    def test_an_old_format_file_is_improved_even_when_cleanup_falls_back(self):
        old = "# T\n\nPublished on x\n\nURL: https://www.youtube.com/watch?v=aaa\n\nTranscript: " + "word " * 120 + "\n"
        done, written = self.regenerate_one(old, video("aaa"))
        self.assertEqual(len(done), 1)
        self.assertIn("## Summary\n\nNew summary", written)

    def test_a_url_line_in_the_description_does_not_count_as_cleaned_text(self):
        existing = ("# T\n\n## Description\n\nSee\nURL: https://example.com/x\n" + "A long description. " * 30 +
                    "\n\nURL: https://www.youtube.com/watch?v=aaa"
                    "\n\n## Summary\n\nOld summary.\n\n## Raw YouTube Transcript\n\n" + "word " * 120 + "\n")
        done, written = self.regenerate_one(existing, video("aaa"))
        self.assertEqual(len(done), 1)

    def test_upcoming_live_and_placeholder_videos_keep_their_file_when_regenerating(self):
        existing = "# T\n\nURL: https://www.youtube.com/watch?v=aaa\n\nOLD A\n"
        for broadcast in ("upcoming", "live"):
            v = video("aaa")
            v["snippet"]["liveBroadcastContent"] = broadcast
            done, written = self.regenerate_one(existing, v)
            self.assertEqual((done, written), ([], existing), broadcast)
        done, written = self.regenerate_one(existing, video("aaa", description="Hi [INSERT DESCRIPTION]"))
        self.assertEqual((done, written), ([], existing))


if __name__ == "__main__":
    unittest.main()
