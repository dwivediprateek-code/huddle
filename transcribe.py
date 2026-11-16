"""Transcription stage: ffmpeg conversion, faster-whisper, optional speaker labels."""
import logging
import os
import subprocess

# Keep CPU math libraries from oversubscribing the 8 physical cores.
os.environ.setdefault("OMP_NUM_THREADS", "8")
os.environ.setdefault("MKL_NUM_THREADS", "8")

log = logging.getLogger("huddle")

AUDIO_EXTS = {".mp3", ".m4a", ".wav", ".mp4", ".mov", ".mkv", ".webm", ".ogg", ".opus", ".aac", ".flac", ".wma", ".amr", ".3gp", ".aiff"}

_model_cache = {}


def is_audio(name):
    return os.path.splitext(name)[1].lower() in AUDIO_EXTS


def convert(src, work_dir):
    """ffmpeg to 16k mono wav. Returns (wav path, duration seconds)."""
    os.makedirs(work_dir, exist_ok=True)
    wav = os.path.join(work_dir, "audio.wav")
    subprocess.run(
        ["ffmpeg", "-y", "-i", src, "-ac", "1", "-ar", "16000", "-vn", wav],
        check=True, capture_output=True)
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
         "default=noprint_wrappers=1:nokey=1", wav],
        check=True, capture_output=True, text=True)
    return wav, float(out.stdout.strip())


def _load_wav(path):
    """Decode our ffmpeg-made 16 kHz mono WAV with the stdlib, skipping PyAV."""
    import wave

    import numpy as np
    with wave.open(path, "rb") as w:
        frames = w.readframes(w.getnframes())
        data = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    return data


def transcribe(wav, model_name, initial_prompt=None):
    """faster-whisper. Returns (segments, language). Missing library raises RuntimeError."""
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise RuntimeError("faster-whisper is not installed. Run ./setup.sh once, then restart Huddle.")
    if model_name not in _model_cache:
        _model_cache[model_name] = WhisperModel(
            model_name, device="cpu", compute_type="int8", download_root=MODEL_DIR,
            cpu_threads=int(os.environ.get("HUDDLE_WHISPER_THREADS", "8")),
            num_workers=1)
    kwargs = {"vad_filter": True}
    if initial_prompt:
        kwargs["initial_prompt"] = (
            "Names, projects, and terms that may appear: " + initial_prompt)
    segments, info = _model_cache[model_name].transcribe(_load_wav(wav), **kwargs)
    segs = [{"start": s.start, "end": s.end, "text": s.text.strip()} for s in segments
            if s.text.strip()]
    return segs, (info.language or "")


MODEL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models", "whisper")


def diarize_device():
    """cuda when a ROCm torch build can see the GPU, else cpu. Override: HUDDLE_DIARIZE_DEVICE."""
    forced = os.environ.get("HUDDLE_DIARIZE_DEVICE", "auto").lower()
    if forced in ("cpu", "cuda"):
        return forced
    try:
        import torch
        return "cuda" if torch.cuda.is_available() else "cpu"
    except Exception:
        return "cpu"


def label_speakers(wav, segments, min_speakers=1, max_speakers=8):
    """pyannote via WhisperX. Returns (segments with speaker labels, speaker count).

    On any failure returns (segments, 0) so a plain transcript still ships.
    """
    try:
        from pyannote.audio import Pipeline
        try:
            from huggingface_hub import whoami
            whoami()  # friendly check; never fatal — models may be cached locally
        except Exception as exc:  # noqa: BLE001
            log.warning("hf token check skipped: %s", exc)
        tok = os.environ.get("HF_TOKEN")
        device = diarize_device()
        if device == "cpu":
            import torch
            try:
                torch.set_num_threads(int(os.environ.get("HUDDLE_TORCH_THREADS", "8")))
                torch.set_num_interop_threads(1)
            except Exception:
                pass
        log.info("diarization on %s", device)
        # PyTorch 2.6+ defaults torch.load(weights_only=True); pyannote 3.x
        # checkpoints need the permissive loader. Shim only inside this call.
        import torch
        _orig_load = torch.load
        torch.load = lambda *a, **k: _orig_load(*a, **{**k, "weights_only": False})
        try:
            try:
                pipeline = Pipeline.from_pretrained(
                    "pyannote/speaker-diarization-3.1", token=tok)
            except TypeError:  # pyannote.audio 3.x
                pipeline = Pipeline.from_pretrained(
                    "pyannote/speaker-diarization-3.1", use_auth_token=tok)
            try:
                pipeline.to(torch.device(device))
            except Exception:
                pass
            for attr, val in (("segmentation_batch_size", int(os.environ.get("HUDDLE_DIARIZE_BATCH", "16"))), ("embedding_batch_size", int(os.environ.get("HUDDLE_DIARIZE_BATCH", "16")))):
                try:
                    setattr(pipeline, attr, val)
                except Exception:
                    pass
            bounds = {}
            if max_speakers and max_speakers >= 1:
                bounds["min_speakers"] = max(1, int(min_speakers))
                bounds["max_speakers"] = int(max_speakers)
            result = pipeline(wav, **bounds)
        finally:
            torch.load = _orig_load
        labels = sorted({label for _, _, label in result.itertracks(yield_label=True)})
        segments = list(segments)
        for seg in segments:
            assigned, best = "", 0.0
            for track, _, label in result.itertracks(yield_label=True):
                overlap = min(seg["end"], track.end) - max(seg["start"], track.start)
                if overlap > best:
                    best, assigned = overlap, label
            seg["speaker"] = assigned or "Speaker ?"
        remap = {old: f"Speaker {i + 1}" for i, old in enumerate(labels)}
        for seg in segments:
            seg["speaker"] = remap.get(seg["speaker"], seg["speaker"])
        # Clean up unattributed segments: inherit the nearest labelled neighbour
        # (forward first, then backward for leading gaps).
        prev = None
        for seg in segments:
            if seg["speaker"] in ("", "Speaker ?"):
                if prev and (seg["start"] - prev["end"]) < 20:
                    seg["speaker"] = prev["speaker"]
            else:
                prev = seg
        nxt = None
        for seg in reversed(segments):
            if seg["speaker"] in ("", "Speaker ?"):
                if nxt:
                    seg["speaker"] = nxt["speaker"]
            else:
                nxt = seg
        labels = sorted({seg["speaker"] for seg in segments if seg["speaker"].startswith("Speaker")})
        return segments, len(labels)
    except Exception as exc:  # noqa: BLE001 - diarization must never kill a meeting
        log.warning("diarization skipped: %s", exc)
        return segments, 0


def make_peaks(src, buckets=160):
    """Waveform peaks for the player: bucketed max amplitude via ffmpeg."""
    import array
    out = subprocess.run(
        ["ffmpeg", "-i", src, "-ac", "1", "-ar", "8000", "-f", "f32le", "-"],
        capture_output=True, check=True)
    data = array.array("f")
    data.frombytes(out.stdout[:buckets * 50 * 4])
    raw = []
    for i in range(buckets):
        chunk = data[i * 50:(i + 1) * 50]
        raw.append(max((abs(x) for x in chunk), default=0.0))
    top = max(raw) or 1.0
    # Normalise so the loudest moment is full height, then ease quiet parts up
    # a little so the waveform reads as a shape rather than a flat line.
    return [round(min(1.0, (v / top) ** 0.6), 3) for v in raw]


EMBED_CACHE = {}


def speaker_embeddings(wav, segments, max_seconds=60):
    """One embedding vector per diarised speaker, from their concatenated turns.

    Returns {speaker label: [floats]}. Never raises: voice matching is optional.
    """
    try:
        from pyannote.audio import Inference, Model
        import numpy as np
        import wave

        model = EMBED_CACHE.get("model")
        if model is None:
            # PyTorch 2.6+ strict torch.load breaks pyannote 3.x checkpoints.
            import torch
            _orig_load = torch.load
            torch.load = lambda *a, **k: _orig_load(*a, **{**k, "weights_only": False})
            try:
                model = Model.from_pretrained(
                    "pyannote/wespeaker-voxceleb-resnet34-LM",
                    use_auth_token=os.environ.get("HF_TOKEN"))
            finally:
                torch.load = _orig_load
            EMBED_CACHE["model"] = model
        inference = EMBED_CACHE.get("inference")
        if inference is None:
            inference = Inference(model, window="whole")
            EMBED_CACHE["inference"] = inference

        with wave.open(wav, "rb") as w:
            rate = w.getframerate()
            raw = w.readframes(w.getnframes())
        audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0

        by_speaker = {}
        for seg in segments:
            label = seg.get("speaker")
            if not label:
                continue
            by_speaker.setdefault(label, []).append(seg)

        import torch
        out = {}
        for label, segs in by_speaker.items():
            pieces, total = [], 0
            for seg in sorted(segs, key=lambda s: -((s["end"] or 0) - (s["start"] or 0))):
                a = max(0, int((seg["start"] or 0) * rate))
                b = min(len(audio), int((seg["end"] or 0) * rate))
                if b - a < rate // 4:  # skip fragments under 250ms
                    continue
                piece = audio[a:b][: rate * 15]
                pieces.append(piece)
                total += len(piece)
                if total >= rate * max_seconds:
                    break
            if not pieces:
                continue
            clip = np.concatenate(pieces)
            emb = inference({"waveform": torch.from_numpy(clip).unsqueeze(0),
                             "sample_rate": rate})
            emb = np.asarray(emb).reshape(-1).astype(float)
            norm = float(np.linalg.norm(emb)) or 1.0
            out[label] = (emb / norm).tolist()
        return out
    except Exception as exc:  # noqa: BLE001
        log.warning("voice embeddings skipped: %s", exc)
        return {}


def transcript_text(segments):
    parts = []
    for seg in segments:
        stamp = format_ts(seg["start"])
        who = f" {seg.get('speaker')}" if seg.get("speaker") else ""
        parts.append(f"[{stamp}]{who}: {seg['text']}")
    return "\n".join(parts)


def format_ts(seconds):
    seconds = int(seconds or 0)
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"
