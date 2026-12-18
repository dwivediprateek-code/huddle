"""Folder watcher and job runner: Inbox -> pipeline -> markdown in pCloud."""
import json
import logging
import os
import shutil
import subprocess
import threading
import time

import database as store
import polish
import summarize
import transcribe
import voices

log = logging.getLogger("huddle")

STABLE_MS = 5000
POLL_S = 10
IGNORE_SUFFIX = (".part", ".partial", ".tmp", "~", ".crdownload", ".partialfile")
IGNORE_PREFIX = (".", "._")


def digest_markdown(today, meetings, actions):
    """A week in a few pages: one line per meeting, this week's tasks, then counts.

    `meetings` are the meetings recorded this week. `actions` are every open item.
    Decisions stay as one line each. Full briefs stay on the meeting page.
    """
    out = [f"# Huddle digest — week of {today}\n"]
    out.append(f"## Meetings this week ({len(meetings)})\n")
    if not meetings:
        out.append("No meetings were processed this week.\n")
    recent_ids = set()
    for m in meetings:
        recent_ids.add(m.get("id"))
        title = m.get("title") or m.get("source_name") or "Meeting"
        when = (m.get("created") or "")[:16]
        line = (m.get("headline") or "").strip()
        if not line:
            line = (m.get("summary") or "").strip().split("\n", 1)[0]
        line = summarize.clip_words(line, 220)
        folder = m.get("folder") or ""
        link = f" — [notes](Meetings/{folder}/summary.md)" if folder else ""
        out.append(f"- **{title}** ({when}) — {line}{link}")
    open_items = [a for a in actions if not a.get("done")]
    recent = [a for a in open_items if a.get("meeting_id") in recent_ids]
    older = [a for a in open_items if a.get("meeting_id") not in recent_ids]
    out.append("\n## Open action items\n")
    if not open_items:
        out.append("(none)\n")
    else:
        counts = {}
        for a in open_items:
            counts[a.get("owner") or "(no owner)"] = counts.get(a.get("owner") or "(no owner)", 0) + 1
        tally = ", ".join(f"{name} {n}" for name, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
        out.append(f"{len(open_items)} open. By owner: {tally}.\n")
        out.append("### From this week's meetings\n")
        if not recent:
            out.append("(none)\n")
        by_owner = {}
        for a in recent:
            by_owner.setdefault(a.get("owner") or "(no owner)", []).append(a)
        for owner in sorted(by_owner):
            out.append(f"#### {owner}")
            for a in by_owner[owner]:
                when = f" *(due {a['due']})*" if a.get("due") else ""
                title = a.get("title") or a.get("source_name") or "Meeting"
                folder = a.get("folder") or ""
                link = f"[{title}](Meetings/{folder}/summary.md)" if folder else title
                out.append(f"- [ ] {a.get('task')}{when} — from {link}")
        if older:
            noun = "item" if len(older) == 1 else "items"
            out.append(f"\n{len(older)} older open {noun} stay on the Tasks page.\n")
    out.append("\n## Decisions this week\n")
    n = 0
    for m in meetings:
        title = m.get("title") or m.get("source_name") or "Meeting"
        for d in m.get("decisions") or []:
            if str(d).strip():
                out.append(f"- {d} — *{title}*")
                n += 1
    if not n:
        out.append("(none)\n")
    return "\n".join(out) + "\n"


class Watcher:
    def __init__(self, watch_dir, out_dir, whisper_model):
        self.watch_dir = os.path.expanduser(watch_dir)
        self.out_dir = os.path.expanduser(out_dir)
        self.meetings_dir = os.path.join(self.out_dir, "Meetings")
        self.errors_dir = os.path.join(self.out_dir, "Errors")
        self.archive_dir = os.path.join(self.out_dir, "Archive")
        self.clips_dir = os.path.join(self.out_dir, "Clips")
        self.work_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "media", "work")
        self.whisper_model = whisper_model
        self.lock = threading.RLock()   # one job at a time: whisper, diarization and the model share the box
        self.thread = None

    def ensure_folders(self):
        for d in (self.watch_dir, self.meetings_dir, self.errors_dir, self.archive_dir,
                  self.clips_dir, self.work_dir):
            os.makedirs(d, exist_ok=True)

    def dirs_for(self, user_id):
        """Owner files stay in pCloud. Every other account writes under media/users/<id>/."""
        owner = None
        try:
            owner = store.owner_id()
        except Exception:
            owner = None
        if not user_id or user_id == owner:
            return {"out": self.out_dir, "meetings": self.meetings_dir, "errors": self.errors_dir,
                    "archive": self.archive_dir, "clips": self.clips_dir}
        base = os.path.join(os.path.dirname(self.work_dir), "users", str(int(user_id)))
        paths = {"out": base,
                 "meetings": os.path.join(base, "Meetings"),
                 "errors": os.path.join(base, "Errors"),
                 "archive": os.path.join(base, "Archive"),
                 "clips": os.path.join(base, "Clips")}
        for path in paths.values():
            os.makedirs(path, exist_ok=True)
        return paths

    def _paths(self, meeting_id):
        row = store.one("select user_id from meetings where id=?", (meeting_id,))
        return self.dirs_for((row or {}).get("user_id"))

    def user_inbox(self, user_id):
        """Where the upload form lands a file. Never the pCloud Inbox."""
        path = os.path.join(os.path.dirname(self.work_dir), "users", str(int(user_id)), "Inbox")
        os.makedirs(path, exist_ok=True)
        return path

    def _bind(self, meeting_id):
        """Background threads do not inherit the request's account."""
        row = store.one("select user_id from meetings where id=?", (meeting_id,))
        user_id = (row or {}).get("user_id") or store.owner_id()
        return store.CURRENT_USER.set(int(user_id))

    def start(self):
        self.ensure_folders()
        self.thread = threading.Thread(target=self._loop, name="huddle-watch", daemon=True)
        self.thread.start()
        self.digest_thread = threading.Thread(target=self._digest_loop, name="huddle-digest", daemon=True)
        self.digest_thread.start()

    def _digest_loop(self):
        """Write the weekly digest on Monday mornings; snapshot the DB nightly."""
        last_backup = ""
        while True:
            try:
                if time.localtime().tm_wday == 0 and time.localtime().tm_hour >= 6:
                    self.write_digest()
                day = time.strftime("%Y-%m-%d")
                if day != last_backup and time.localtime().tm_hour >= 3:
                    self.backup_db()
                    last_backup = day
            except Exception as exc:  # noqa: BLE001
                log.exception("digest/backup: %s", exc)
            time.sleep(3600)

    def backup_db(self):
        """Nightly gzipped snapshot of data.sqlite into pCloud Backups."""
        import gzip
        backup_dir = os.path.join(self.out_dir, "Backups")
        os.makedirs(backup_dir, exist_ok=True)
        src = store.db_path()
        dest = os.path.join(backup_dir, f"huddle-db-{time.strftime('%Y-%m-%d')}.sqlite.gz")
        if os.path.exists(dest):
            return dest
        with open(src, "rb") as fin, gzip.open(dest, "wb") as fout:
            fout.write(fin.read())
        log.info("db snapshot: %s", dest)
        return dest

    def write_digest(self, force=False):
        """digest-<date>.md in the pCloud folder: a short week, not the full briefs."""
        import json as _json
        import datetime
        today = datetime.date.today()
        path = os.path.join(self.out_dir, f"digest-{today.isoformat()}.md")
        if os.path.exists(path) and not force:
            return path
        week_ago = (today - datetime.timedelta(days=7)).strftime("%Y-%m-%d %H:%M")
        owner = store.owner_id()
        token = store.CURRENT_USER.set(owner)
        try:
            meetings = store.all_rows(
                "select * from meetings where status='done' and user_id=? and created >= ? order by id desc",
                (owner, week_ago))
            actions = store.open_actions(owner)
        finally:
            store.CURRENT_USER.reset(token)
        for m in meetings:
            try:
                m["decisions"] = _json.loads(m["decisions"] or "[]")
            except (TypeError, ValueError):
                m["decisions"] = []
        text = digest_markdown(today.isoformat(), meetings, actions)
        with open(path, "w") as f:
            f.write(text)
        log.info("digest written: %s", path)
        return path

    def _loop(self):
        while True:
            try:
                self.ingest()
            except Exception as exc:  # noqa: BLE001
                log.exception("watch loop: %s", exc)
            time.sleep(POLL_S)

    def _stable(self, path):
        try:
            size1 = os.path.getsize(path)
        except OSError:
            return False
        time.sleep(STABLE_MS / 1000)
        try:
            return os.path.getsize(path) == size1
        except OSError:
            return False

    def ingest(self):
        if store.get_setting("queue_paused") == "1":
            return  # paused from Settings so manual re-runs can go first
        self._ingest_dir(self.watch_dir, store.owner_id())
        root = os.path.join(os.path.dirname(self.work_dir), "users")
        if not os.path.isdir(root):
            return
        for name in sorted(os.listdir(root)):
            if not name.isdigit():
                continue
            inbox = os.path.join(root, name, "Inbox")
            if os.path.isdir(inbox):
                self._ingest_dir(inbox, int(name))

    def _ingest_dir(self, directory, user_id):
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            return
        for name in names:
            if name.startswith(IGNORE_PREFIX) or name.endswith(IGNORE_SUFFIX):
                continue
            if not transcribe.is_audio(name):
                continue
            path = os.path.join(directory, name)
            if not os.path.isfile(path) or not self._stable(path):
                continue
            # Belt and braces: never start while any meeting is still working.
            running = store.one("select count(*) c from meetings where status='working'")
            if running and running["c"]:
                break
            if not self.lock.acquire(blocking=False):
                break  # a meeting is running; catch this file on a later pass
            try:
                # Claim the file by moving it out of the Inbox right away so the
                # next poll never sees it twice.
                staging = os.path.join(self.work_dir, "staging")
                os.makedirs(staging, exist_ok=True)
                claimed = os.path.join(staging, self.unique(staging, name))
                shutil.move(path, claimed)
                self.process(claimed, user_id=user_id)
            finally:
                self.lock.release()

    # ---- the pipeline ----

    def process(self, path, user_id=None):
        name = os.path.basename(path)
        user_id = int(user_id or store.owner_id())
        token = store.CURRENT_USER.set(user_id)
        try:
            log.info("processing %s for user %s", name, user_id)
            # A retry copies the original back to the Inbox and marks its old
            # row queued. Reuse that row instead of creating a duplicate.
            existing = store.one(
                "select id from meetings where user_id=? and source_name=? and status='queued'"
                " order by id desc limit 1", (user_id, name))
            if existing:
                meeting_id = existing["id"]
                store.set_status(meeting_id, "working", "Converting audio")
                store.log_event(meeting_id, f"Picked up {name} again")
            else:
                meeting_id = store.create_meeting(folder=self.folder_for(name), source_name=name,
                                                  status="working", detail="Converting audio", user_id=user_id)
                store.log_event(meeting_id, f"Picked up {name}")
            try:
                self._run(meeting_id, path, name)
            except Exception as exc:  # noqa: BLE001
                log.exception("failed: %s", name)
                store.set_status(meeting_id, "error", "", f"{type(exc).__name__}: {exc}")
                store.log_event(meeting_id, f"Failed: {exc}")
                self._to_errors(path, name, str(exc), user_id)
        finally:
            store.CURRENT_USER.reset(token)

    def _run(self, meeting_id, path, name):
        stem = self.slug(name)
        work = os.path.join(self.work_dir, f"{meeting_id}-{stem}")
        vocab = store.get_setting("vocabulary", "")
        style = self.meeting_style(meeting_id)
        store.run(
            "update meetings set summary_style=? where id=? and (summary_style is null or summary_style='')",
            (style, meeting_id))
        if os.path.isfile(os.path.join(work, "audio.wav")):
            store.log_event(meeting_id, "Reusing the converted audio from the previous attempt")
            wav = os.path.join(work, "audio.wav")
            duration = 0.0
            try:
                out = subprocess.run(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                     "default=noprint_wrappers=1:nokey=1", wav],
                    check=True, capture_output=True, text=True)
                duration = float(out.stdout.strip())
            except Exception:
                pass
        else:
            store.set_status(meeting_id, "working", "Converting audio")
            store.log_event(meeting_id, "Converting to 16 kHz mono WAV")
            wav, duration = transcribe.convert(path, work)

        store.set_status(meeting_id, "working", "Transcribing")
        store.log_event(meeting_id, f"Transcribing with whisper {self.whisper_model}")
        segments, language = transcribe.transcribe(wav, self.whisper_model, initial_prompt=vocab)

        store.set_status(meeting_id, "working", "Labeling speakers")
        if os.environ.get("HF_TOKEN"):
            store.log_event(meeting_id, "Labeling speakers with pyannote")
            sp_min = int(store.get_setting("speaker_min", "2") or 2)
            sp_max = int(store.get_setting("speaker_max", "8") or 8)
            segments, speaker_count = transcribe.label_speakers(
                wav, segments, min_speakers=sp_min, max_speakers=sp_max)
            if speaker_count:
                store.log_event(meeting_id, f"Found {speaker_count} speakers")
                embeddings = transcribe.speaker_embeddings(wav, segments)
                if embeddings:
                    store.save_meeting_voices(meeting_id, embeddings)
                    mapping = voices.apply_to_segments(segments, embeddings)
                    if mapping:
                        store.log_event(
                            meeting_id,
                            "Recognised by voice: " + ", ".join(f"{k} is {v}" for k, v in mapping.items()))
            else:
                store.log_event(meeting_id, "Speaker labeling skipped; transcript kept as-is")
                speaker_count = 0
        else:
            speaker_count = 0
            store.log_event(meeting_id, "No HF_TOKEN set; transcript has no speaker labels")

        text = transcribe.transcript_text(segments)
        if not text:
            raise RuntimeError("no speech found in the recording")
        # Keep the transcript as soon as we have it, so a summarize-stage
        # failure can be re-run without transcribing again.
        store.run("update meetings set transcript_text=? where id=?", (text, meeting_id))

        store.set_status(meeting_id, "working", "Summarizing")
        store.log_event(meeting_id, f"Asking {summarize.opencode_model()} for the summary")
        result = summarize.summarize(text, known_people=store.known_people(), style=style,
                                    reader=self.reader_name())
        for item in result.get("action_items") or []:
            item["owner"] = store.canonical_owner(item.get("owner"))
        result.update(duration=duration, language=language, speaker_count=max(speaker_count, 0),
                      transcript_text=text)

        store.save_result(meeting_id, result, segments)
        store.log_event(meeting_id, f"Saved {len(result.get('action_items') or [])} action items")

        folder = self.meeting_folder(meeting_id, result.get("title") or stem)
        store.run("update meetings set folder=? where id=?", (folder, meeting_id))
        self.write_markdown(meeting_id, result)
        archive = self._paths(meeting_id)["archive"]
        os.makedirs(archive, exist_ok=True)
        if os.path.dirname(os.path.abspath(path)) != os.path.abspath(archive):
            path = shutil.move(path, self.unique(archive, name))
        store.run("update meetings set archive=? where id=?",
                  (os.path.basename(path), meeting_id))
        shutil.rmtree(work, ignore_errors=True)
        try:
            peaks_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "media", "peaks")
            os.makedirs(peaks_dir, exist_ok=True)
            peaks = transcribe.make_peaks(path)
            with open(os.path.join(peaks_dir, f"{meeting_id}.json"), "w") as f:
                json.dump(peaks, f)
        except Exception as exc:  # noqa: BLE001 - waveform is cosmetic
            log.warning("peaks failed: %s", exc)
        store.log_event(meeting_id, "Done")
        self.postprocess(meeting_id)

    def postprocess(self, meeting_id):
        """Transcript polish + speaker-name suggestions (non-fatal)."""
        if store.get_setting("auto_polish", "1") != "1":
            return
        try:
            store.set_status(meeting_id, "working", "Polishing transcript")
            changed, batches, err = polish.polish(meeting_id)
            if changed:
                store.log_event(meeting_id, f"Polished {changed} transcript line(s) over {batches} batch(es)")
            elif err:
                store.log_event(meeting_id, f"Transcript polish skipped: {err}")
            else:
                store.log_event(meeting_id, "Transcript already clean")
            sugg = polish.suggest_speakers(meeting_id)
            if sugg:
                store.log_event(meeting_id,
                                "Speaker suggestions: " + ", ".join(f"{s['speaker']} → {s['name']}" for s in sugg))
        except Exception as exc:  # noqa: BLE001
            store.log_event(meeting_id, f"Post-processing failed: {exc}")
        finally:
            store.set_status(meeting_id, "done")
            self.rewrite_markdown(meeting_id)

    def folder_for(self, name):
        return self.slug(name)

    def meeting_folder(self, meeting_id, title):
        base = self.slug(f"{meeting_id}-{title}")
        path = os.path.join(self._paths(meeting_id)["meetings"], base)
        os.makedirs(path, exist_ok=True)
        return base

    def resummarize(self, meeting_id):
        """Re-run only the summary from the saved transcript (fast, keeps labels).
        Waits for any running job first (one job at a time)."""
        token = self._bind(meeting_id)
        try:
            self._resummarize(meeting_id)
        finally:
            store.CURRENT_USER.reset(token)

    def _resummarize(self, meeting_id):
        m = store.one("select * from meetings where id=?", (meeting_id,))
        if not m or not m["transcript_text"]:
            return
        with self.lock:
            store.set_status(meeting_id, "working", "Summarizing")
            store.log_event(meeting_id, "Re-summarizing from the saved transcript")
            try:
                result = summarize.summarize(m["transcript_text"],
                                             known_people=store.known_people(),
                                             style=self.meeting_style(meeting_id),
                                             reader=self.reader_name())
                for item in result.get("action_items") or []:
                    item["owner"] = store.canonical_owner(item.get("owner"))
                prev_done = {a["task"].strip().lower(): a["done"] for a in
                             store.all_rows("select task, done from action_items where meeting_id=?", (meeting_id,))}
                result.update(duration=m["duration"], language=m["language"],
                              speaker_count=m["speakers"], transcript_text=m["transcript_text"])
                lines = [{"start": l["start"], "end": l["end"], "speaker": l["speaker"], "text": l["text"]}
                         for l in store.all_rows(
                             "select start, end, speaker, text from transcript_lines where meeting_id=? order by position",
                             (meeting_id,))]
                store.save_result(meeting_id, result, lines)
                for a in store.all_rows("select id, task from action_items where meeting_id=?", (meeting_id,)):
                    if prev_done.get((a["task"] or "").strip().lower()):
                        store.run("update action_items set done=1 where id=?", (a["id"],))
                self.rewrite_markdown(meeting_id)
                store.log_event(meeting_id, "Re-summary done")
            except Exception as exc:  # noqa: BLE001
                store.set_status(meeting_id, "error", "", str(exc))
                store.log_event(meeting_id, f"Re-summary failed: {exc}")

    def meeting_style(self, meeting_id):
        """The template for this meeting, or the account default."""
        row = store.one("select summary_style from meetings where id=?", (meeting_id,))
        style = ((row or {}).get("summary_style") or "").strip()
        if style in summarize.STYLES:
            return style
        return store.get_setting("style", "general") or "general"

    def rewrite_brief(self, meeting_id, replace=False):
        """Re-write only the narrative summary from the stored structured record."""
        token = self._bind(meeting_id)
        try:
            self._rewrite_brief(meeting_id, replace=replace)
        finally:
            store.CURRENT_USER.reset(token)

    def reader_name(self):
        """Name of the account the current meeting belongs to; briefs address them as "you"."""
        user = store.user_by_id(store.uid() or store.owner_id()) or {}
        return (user.get("name") or "").strip()

    def _rewrite_brief(self, meeting_id, replace=False):
        m = store.one("select * from meetings where id=?", (meeting_id,))
        if not m:
            return
        with self.lock:
            data = {
                "title": m["title"], "headline": m["headline"],
                "insights": json.loads(m["insights"]) if m["insights"] else [],
                "decisions": json.loads(m["decisions"]) if m["decisions"] else [],
                "detailed_notes": json.loads(m["detailed_notes"]) if m["detailed_notes"] else [],
            }
            if not (data["detailed_notes"] or data["headline"]):
                store.log_event(meeting_id, "Rewrite brief skipped: no notes to work from")
                return
            store.set_status(meeting_id, "working", "Writing the brief")
            store.log_event(meeting_id, "Rewriting the brief from the saved notes")
            try:
                brief = summarize.write_brief(data, self.meeting_style(meeting_id), self.reader_name())
                longer = len(brief) > len(m["summary"] or "")
                # An interview rewrite is a different shape, so a shorter brief can still be the one to keep.
                replaced = replace and len(brief) >= 800
                if longer or replaced:
                    store.run("update meetings set summary=?, status='done', detail='' where id=?",
                              (brief, meeting_id))
                    store.fts_update(meeting_id, m["title"], brief, m["transcript_text"])
                    self.rewrite_markdown(meeting_id)
                    store.log_event(meeting_id, f"Brief rewritten ({len(brief)} chars)")
                else:
                    store.set_status(meeting_id, "done")
                    store.log_event(meeting_id, "Brief rewrite produced nothing longer; kept the old one")
            except Exception as exc:  # noqa: BLE001
                store.set_status(meeting_id, "done")
                store.log_event(meeting_id, f"Brief rewrite failed: {exc}")

    def write_markdown(self, meeting_id, result):
        import textwrap

        m = store.one("select * from meetings where id=?", (meeting_id,))
        folder = m["folder"]
        path = os.path.join(self._paths(meeting_id)["meetings"], folder)
        os.makedirs(path, exist_ok=True)
        actions = store.all_rows(
            "select * from action_items where meeting_id=? order by position", (meeting_id,))
        lines = store.all_rows(
            "select start, end, speaker, text from transcript_lines where meeting_id=? order by position",
            (meeting_id,))

        def wrap(text, width=96):
            return "\n".join(textwrap.wrap(text, width=width)) if text else ""

        meta_bits = []
        if m:
            if m["created"]:
                meta_bits.append(f"**Date:** {m['created'][:16]}")
            if m["duration"]:
                meta_bits.append(f"**Duration:** {int(m['duration']//60)} min {int(m['duration']%60)} s")
            if m["language"]:
                meta_bits.append(f"**Language:** {m['language']}")
            names = [r["speaker"] for r in store.all_rows(
                "select distinct speaker from transcript_lines where meeting_id=? and speaker!=''",
                (meeting_id,))]
            if names:
                meta_bits.append(f"**Speakers:** {', '.join(names)}")

        summary_ps = [" ".join(s.strip().split()) for s in (result.get("summary") or "").split("\n") if s.strip()]
        if not summary_ps and result.get("summary"):
            summary_ps = [result["summary"]]

        with open(os.path.join(path, "summary.md"), "w") as f:
            f.write(f"# {result.get('title') or 'Meeting'}\n\n")
            if meta_bits:
                f.write("  \n".join(meta_bits) + "\n\n")
            if result.get("headline"):
                f.write(f"> {result['headline']}\n\n")
            f.write("## Summary\n\n")
            f.write("\n\n".join(wrap(p) for p in summary_ps) if summary_ps else "_Not ready._")
            f.write("\n\n")
            if result.get("insights"):
                f.write("## Key insights\n\n")
                for i in result["insights"]:
                    f.write(f"- {i}\n")
                f.write("\n")
            if result.get("detailed_notes"):
                f.write("## Detailed notes\n\n")
                for n in result["detailed_notes"]:
                    f.write(f"- {n}\n")
                f.write("\n")
            if result.get("speaker_profiles"):
                f.write("## Speaker style & tone\n\n")
                for p in result["speaker_profiles"]:
                    f.write(f"### {p.get('speaker') or 'Speaker'}\n\n")
                    for key in ("tone", "demeanour", "style", "mood"):
                        if p.get(key):
                            f.write(f"- **{key.capitalize()}:** {p[key]}\n")
                    for pat in p.get("patterns") or []:
                        f.write(f"- {pat}\n")
                    if p.get("evidence"):
                        f.write(f"\n> {p['evidence']}\n")
                    f.write("\n")
            f.write("## Decisions\n\n")
            for d in result.get("decisions") or []:
                f.write(f"- {d}\n")
            if not result.get("decisions"):
                f.write("_None recorded._\n")
            f.write("\n## Open questions\n\n")
            for d in result.get("open_questions") or []:
                f.write(f"- {d}\n")
            if not result.get("open_questions"):
                f.write("_None recorded._\n")
            if result.get("quotes"):
                f.write("\n## In their words\n\n")
                for q in result["quotes"]:
                    f.write(f"> {q}\n\n")
            topics = result.get("topics") or []
            if topics:
                f.write("\n## Topics\n\n" + " ".join(f"`{t}`" for t in topics) + "\n")

        with open(os.path.join(path, "actions.md"), "w") as f:
            f.write(f"# Action items — {result.get('title') or 'Meeting'}\n\n")
            if not actions:
                f.write("_No action items._\n")
            by_owner = {}
            for a in actions:
                by_owner.setdefault(a["owner"] or "Unassigned", []).append(a)
            for owner in sorted(by_owner):
                f.write(f"## {owner}\n\n")
                for a in by_owner[owner]:
                    due = f" — due `{a['due']}`" if a["due"] else ""
                    done = "x" if a["done"] else " "
                    f.write(f"- [{done}] {a['task']}{due}\n")
                f.write("\n")

        with open(os.path.join(path, "transcript.md"), "w") as f:
            f.write(f"# Transcript — {result.get('title') or 'Meeting'}\n\n")
            if meta_bits:
                f.write("  \n".join(meta_bits) + "\n\n---\n\n")
            if not lines:
                f.write(result.get("transcript_text") or "")
            blocks = []
            for l in lines:
                stamp = transcribe.format_ts(l["start"])
                who = l["speaker"] or "Speaker"
                if blocks and blocks[-1]["who"] == who and l["start"] - blocks[-1]["last"] < 60:
                    blocks[-1]["text"].append(l["text"])
                    blocks[-1]["last"] = l["end"]
                else:
                    blocks.append({"who": who, "at": stamp, "text": [l["text"]], "last": l["end"]})
            for b in blocks:
                f.write(f"**{b['who']}** · `{b['at']}`\n\n")
                f.write(wrap(" ".join(b["text"])) + "\n\n")

    def rewrite_markdown(self, meeting_id):
        m = store.one("select * from meetings where id=?", (meeting_id,))
        if not m or m["status"] != "done":
            return
        import transcribe as tr
        lines = store.all_rows(
            "select start, end, speaker, text from transcript_lines where meeting_id=? order by position",
            (meeting_id,))
        if lines:
            text = tr.transcript_text([{"start": l["start"], "end": l["end"],
                                        "speaker": l["speaker"], "text": l["text"]} for l in lines])
            store.run("update meetings set transcript_text=? where id=?", (text, meeting_id))
            m["transcript_text"] = text
        result = {"title": m["title"], "summary": m["summary"],
                  "headline": m["headline"] if "headline" in m.keys() else "",
                  "insights": json.loads(m["insights"]) if m["insights"] else [],
                  "detailed_notes": json.loads(m["detailed_notes"]) if m["detailed_notes"] else [],
                  "speaker_profiles": json.loads(m["speaker_profiles"]) if m["speaker_profiles"] else [],
                  "quotes": json.loads(m["quotes"]) if m["quotes"] else [],
                  "decisions": json.loads(m["decisions"]), "open_questions": json.loads(m["open_questions"]),
                  "topics": json.loads(m["topics"]), "transcript_text": m["transcript_text"]}
        self.write_markdown(meeting_id, result)

    def make_clip(self, meeting_id, start, end):
        """ffmpeg-cut a soundbite from the archived recording into Clips/."""
        src = self.recording_path(meeting_id)
        if not src:
            raise RuntimeError("no archived recording to cut from")
        m = store.one("select folder from meetings where id=?", (meeting_id,))
        dest_dir = os.path.join(self._paths(meeting_id)["clips"], m["folder"])
        os.makedirs(dest_dir, exist_ok=True)
        name = f"clip-{int(start):06d}-{int(end):06d}.mp3"
        dest = os.path.join(dest_dir, name)
        n = 2
        while os.path.exists(dest):
            dest = os.path.join(dest_dir, f"clip-{int(start):06d}-{int(end):06d}-{n}.mp3")
            n += 1
        subprocess.run(
            ["ffmpeg", "-y", "-ss", str(max(0.0, start)), "-to", str(end), "-i", src,
             "-ac", "1", "-b:a", "96k", dest],
            check=True, capture_output=True)
        return dest

    def clips_for(self, meeting_id):
        m = store.one("select folder from meetings where id=?", (meeting_id,))
        clip_dir = os.path.join(self._paths(meeting_id)["clips"], m["folder"]) if m else ""
        if not m or not os.path.isdir(clip_dir):
            return []
        return sorted(os.listdir(clip_dir))

    def ensure_meeting_voices(self, meeting_id, force=False):
        """Compute voice fingerprints for a meeting's speakers.

        Uses the labels currently in transcript_lines, so after a rename the
        embeddings carry the real names. force=True recomputes even if present.
        """
        if not force:
            existing = store.one("select count(*) c from meeting_voices where meeting_id=?", (meeting_id,))
            if existing and existing["c"]:
                return
        rows = store.all_rows(
            "select speaker, start, end from transcript_lines where meeting_id=?" , (meeting_id,))
        rows = [r for r in rows if r["speaker"]]
        src = self.recording_path(meeting_id)
        if not rows or not src:
            return
        work = os.path.join(self.work_dir, f"voices-{meeting_id}")
        try:
            wav, _ = transcribe.convert(src, work)
        except Exception:
            log.exception("voice enrollment: convert failed")
            return
        emb = transcribe.speaker_embeddings(wav, rows)
        if emb:
            store.save_meeting_voices(meeting_id, emb)
            # Named speakers become voice profiles automatically.
            for spk_name, vec in emb.items():
                if spk_name and not spk_name.startswith("Speaker"):
                    voices.save_profile(spk_name, vec)
                    store.log_event(meeting_id, f"Voice profile saved for {spk_name}")
        shutil.rmtree(work, ignore_errors=True)

    def _to_errors(self, path, name, message, user_id=None):
        try:
            errors = self.dirs_for(user_id)["errors"] if user_id else self.errors_dir
            os.makedirs(errors, exist_ok=True)
            stem, _ext = os.path.splitext(name)
            if os.path.isfile(path):
                dest = os.path.join(errors, self.unique(errors, name))
                shutil.move(path, dest)
            with open(os.path.join(errors, stem + ".error.txt"), "w") as f:
                f.write(message + "\n")
        except OSError:
            log.exception("could not move failed file to Errors")

    def retry(self, meeting_id):
        """Re-queue an errored meeting from its copy in Archive or Errors."""
        m = store.one("select source_name, user_id from meetings where id=?", (meeting_id,))
        if not m:
            return False
        paths = self.dirs_for(m["user_id"])
        for d in (paths["archive"], paths["errors"], os.path.join(self.work_dir, "staging")):
            cand = os.path.join(d, m["source_name"])
            if os.path.isfile(cand):
                # The owner's Inbox is pCloud. Everyone else's retry stays in their own inbox.
                if m["user_id"] and m["user_id"] != store.owner_id():
                    dest_dir = self.user_inbox(m["user_id"])
                else:
                    dest_dir = self.watch_dir
                shutil.copy(cand, os.path.join(dest_dir, m["source_name"]))
                store.set_status(meeting_id, "queued", "Re-queued")
                store.log_event(meeting_id, "Re-queued for another run")
                return True
        return False

    def reprocess(self, meeting_id):
        """Rerun a meeting. Full pipeline from the archived copy when available,
        otherwise just the summary from the stored transcript. Waits for any
        running job to finish first (one job at a time)."""
        token = self._bind(meeting_id)
        try:
            self._reprocess(meeting_id)
        finally:
            store.CURRENT_USER.reset(token)

    def _reprocess(self, meeting_id):
        m = store.one("select * from meetings where id=?", (meeting_id,))
        if not m:
            return
        paths = self.dirs_for(m["user_id"])
        with self.lock:
            source = None
            for d in (paths["archive"], paths["errors"], os.path.join(self.work_dir, "staging")):
                cand = os.path.join(d, m["source_name"])
                if os.path.isfile(cand):
                    source = cand
                    break
            if source:
                store.set_status(meeting_id, "working", "Re-running")
                store.log_event(meeting_id, "Re-running the full pipeline")
                try:
                    self._run(meeting_id, source, m["source_name"])
                except Exception as exc:  # noqa: BLE001
                    store.set_status(meeting_id, "error", "", str(exc))
                    store.log_event(meeting_id, f"Re-run failed: {exc}")
                return
            if m["transcript_text"]:
                self._resummarize(meeting_id)  # re-entrant lock; account already bound
            else:
                store.log_event(meeting_id, "Nothing to re-run: no archived recording and no transcript")

    def recording_path(self, meeting_id):
        """The archived recording for a meeting, or None."""
        m = store.one("select source_name, archive, user_id from meetings where id=?", (meeting_id,))
        if not m:
            return None
        archive = self.dirs_for(m["user_id"])["archive"]
        if m["archive"]:
            cand = os.path.join(archive, m["archive"])
            if os.path.isfile(cand):
                return cand
        stem, ext = os.path.splitext(m["source_name"])
        cands = sorted(g for g in os.listdir(archive)
                       if g.startswith(stem) and g.endswith(ext)) if os.path.isdir(archive) else []
        return os.path.join(archive, cands[0]) if cands else None

    @staticmethod
    def slug(text):
        stem, _ = os.path.splitext(text)
        keep = [c if (c.isalnum() or c in "-_ ") else "-" for c in stem]
        slug = "".join(keep).strip().replace(" ", "-").lower()
        return (slug or "meeting")[:80]

    @staticmethod
    def unique(directory, name):
        stem, ext = os.path.splitext(name)
        cand = os.path.join(directory, name)
        n = 2
        while os.path.exists(cand):
            cand = os.path.join(directory, f"{stem}-{n}{ext}")
            n += 1
        return cand
